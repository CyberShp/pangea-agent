"""Graph path for ``source-first-v1`` Runs.

The legacy graph remains available for frozen legacy contracts.  New Runs use
this path, where planning and worker output are append-only notes and the
Graph only coordinates explicit machine handles supplied by the Agent.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from copy import deepcopy
from pathlib import Path
from typing import Any

from pangea_agent.agent_io import read_json, write_json
from pangea_agent.analysis_scenarios import PROFILE, freeze_scene, frozen_scene, scene_rubric_paths, scene_task_inputs
from pangea_agent.assets import analysis_asset_inputs
from pangea_agent.documents.coverage import match_coverage_records, relevant_zero_coverage
from pangea_agent.documents.incremental import (
    prepare_incremental, incremental_assets, finish_incremental, attach_incremental_inputs,
)
from pangea_agent.flow_stability import freeze_flow_inputs, attach_flow_comparison, attach_flow_stability_input
from pangea_agent.fs_paths import long_path
from pangea_agent.graph.result_store import active_records, copy_result_for_closure, initialize_result, read_result
from pangea_agent.graph.state import PangeaState
from pangea_agent.graph.workflow_store import (
    add_action,
    load_progress,
    run_directory,
    save_progress,
    source_first_index_path,
    source_first_result_path,
    source_first_task_path,
    source_first_version_set_path,
    project_path,
)
from pangea_agent.inventory.languages import detect_analysis_languages, language_mode
from pangea_agent.inventory.multilanguage import build_inventory, scoped_languages
from pangea_agent.inventory.lua_source_scanner import build_lua_inventory
from pangea_agent.inventory.source_access import resolve_binding, expand_owned_files
from pangea_agent.inventory.source_regions import build_source_index
from pangea_agent.runtime_timing import runtime_timing
from pangea_agent.inventory.source_scanner import build_lightweight_inventory
from pangea_agent.methodology import freeze_enabled_methodologies
from pangea_agent.models.analysis import ActionState, RepositoryRef, WorkflowProgress
from pangea_agent.models.source_first import SourceBinding
from pangea_agent.repositories.resolver import resolve_repositories_from_contract
from pangea_agent.test_capabilities import attach_test_capabilities, freeze_test_capabilities


def _safe_key(value: str, fallback: str = "unit") -> str:
    value = re.sub(r"[^A-Za-z0-9_-]+", "-", str(value)).strip("-_")
    return (value or fallback)[:80]


def _path(value: str | Path) -> str:
    return str(Path(value))


def _normalize_context_path(value: str) -> str:
    from pangea_agent.graph.nodes.prepare_inputs import _normalize_context_path as normalize

    return normalize(value)


def _explicit_context_files(repositories: list[dict], context_scope: list[str], expansion: dict) -> list[dict]:
    from pangea_agent.graph.nodes.prepare_inputs import _explicit_context_files as resolve_context

    return resolve_context(repositories, context_scope, expansion)


def _freeze_sources(state: PangeaState, repositories: list[dict], expansion: dict,
                    reference_roots: dict | None = None) -> list[dict]:
    from pangea_agent.graph.nodes.prepare_inputs import _freeze_sources as freeze

    return freeze(state, repositories, expansion, reference_roots)


def _compact_inventory(inventory: dict, expansion: dict, analysis_language: str) -> dict:
    from pangea_agent.graph.nodes.prepare_inputs import _compact_inventory as compact

    return compact(inventory, expansion, analysis_language)


def _coverage_for_owned_sources(records: list[dict], expansion: dict) -> list[dict]:
    from pangea_agent.graph.nodes.prepare_inputs import _coverage_for_owned_sources as coverage

    return coverage(records, expansion)


def _freeze_test_case_examples(state: PangeaState, examples: list[str]) -> list[str]:
    from pangea_agent.graph.nodes.prepare_inputs import _freeze_test_case_examples as freeze

    return freeze(state, examples)


def _all_scope_paths(expansion: dict) -> list[dict[str, str]]:
    paths: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for group in expansion.get("groups", []):
        if not isinstance(group, dict) or not group.get("repo_id"):
            continue
        repo_id = str(group["repo_id"])
        for key in ("code_paths", "context_paths"):
            values = group.get(key, [])
            for value in values if isinstance(values, list) else []:
                item = (repo_id, str(value).replace("\\", "/"))
                if item in seen:
                    continue
                seen.add(item)
                paths.append({"repo_id": item[0], "path": item[1]})
    return paths


def _scope_paths(expansion: dict, key: str) -> list[dict[str, str]]:
    paths: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for group in expansion.get("groups", []):
        if not isinstance(group, dict) or not group.get("repo_id"):
            continue
        for value in group.get(key, []):
            pair = (str(group["repo_id"]), str(value).replace("\\", "/"))
            if pair not in seen:
                seen.add(pair)
                paths.append({"repo_id": pair[0], "path": pair[1]})
    return paths


def _analysis_allowed_paths(
    analysis_profile: str | None,
    expansion: dict,
    selected_paths: list[dict[str, str]],
) -> list[dict[str, str]]:
    """Return frozen files an Analysis worker may read.

    Behavior-test analysis needs the complete explicitly requested source
    contract and its already frozen references, even when Planning omits a
    relevant context file. Read access does not assign analysis ownership or
    require reading every reference. Live files remain outside this boundary.
    """

    candidates = list(selected_paths)
    if analysis_profile in {"behavior-test-v1", PROFILE}:
        candidates.extend(_all_scope_paths(expansion))
    allowed: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in candidates:
        pair = (str(item["repo_id"]), str(item["path"]).replace("\\", "/"))
        if pair in seen:
            continue
        seen.add(pair)
        allowed.append({"repo_id": pair[0], "path": pair[1]})
    return allowed


def _freeze_source_first_rubrics(run_dir: Path) -> dict[str, str]:
    source = project_path("src", "pangea_agent", "rubrics", "builtin")
    destination = run_dir / "inputs" / "methodologies" / "builtin"
    if destination.is_dir():
        return {path.stem: str(path) for path in destination.glob("*.md")}
    destination.mkdir(parents=True, exist_ok=True)
    frozen: dict[str, str] = {}
    for path in sorted(source.glob("*.md")):
        target = destination / path.name
        if not target.exists():
            shutil.copyfile(path, target)
        frozen[path.stem] = str(target)
    return frozen


def _input(input_id: str, path: str | Path, label: str) -> dict[str, str]:
    return {"input_id": input_id, "path": str(path), "label": label}


def _example_inputs(state: PangeaState) -> list[dict[str, str]]:
    manifest = run_directory(state) / "inputs" / "test-case-examples.json"
    if not manifest.is_file():
        return []
    return [
        _input(f"example_{number:03d}", path, f"用户附件 {Path(path).name}")
        for number, path in enumerate(read_json(manifest), 1)
    ]


def _analysis_rubric_names(
    analysis_profile: str | None,
    analysis_language: str,
    methodology_ids: list[str] | None = None,
    analysis_languages: list[str] | None = None,
) -> list[str]:
    languages = analysis_languages or [analysis_language]
    language_rubrics = [f"{language}_analysis" for language in languages]
    if len(languages) > 1 and "mixed_analysis" not in language_rubrics:
        language_rubrics.append("mixed_analysis")
    if analysis_profile == "behavior-test-v1":
        # Preserve the old profile while adding script and interoperability guidance.
        return ["behavior_test_generation", *[name for name in language_rubrics
                if name in {"python_analysis", "shell_analysis", "mixed_analysis"}]]
    return [
        *language_rubrics,
        "dfx",
        "risk_reproducibility",
        "test_case_generation",
        *(methodology_ids or []),
    ]


def prepare_source_first_inputs(state: PangeaState) -> PangeaState:
    """Freeze source/input material and create exactly one planning action."""

    contract = state["task_contract"]
    run_dir = run_directory(state)
    incremental = prepare_incremental(state)
    scene = freeze_scene(run_dir, contract)
    assets = incremental_assets(incremental) if incremental else analysis_asset_inputs(state["data_root"], contract.get("asset_ids"),
                                  expected_revisions=(contract.get("asset_revisions") or {}) if scene else None)
    if scene and scene["coverage_requirement"] == "required" and not assets["coverage_diagnostics"]:
        raise ValueError("COVERAGE_INPUT_REQUIRED: 覆盖率分析需要已解析的覆盖率资产；请先查询或导入数据")
    freeze_enabled_methodologies(state["data_root"], run_dir, state["run_id"])
    freeze_test_capabilities(state["data_root"], run_dir, incremental=incremental)
    frozen_rubrics = _freeze_source_first_rubrics(run_dir)
    supplement = incremental and incremental["request"]["mode"] == "supplement"
    repositories = incremental["repositories"] if supplement else resolve_repositories_from_contract(contract, state["data_root"])
    from pangea_agent.inventory.scope_preview import assert_scope_revision
    if not supplement:
        assert_scope_revision(contract, state["data_root"])
    requested_scope = list(contract.get("source_scope") or ["."])
    detection_scope = requested_scope + ([relative for _, relative in incremental["changed_keys"]] if incremental and not supplement else [])
    analysis_languages = (incremental["parent_manifest"].get("analysis_languages") or
                          [incremental["parent_manifest"]["analysis_language"]]) if supplement else detect_analysis_languages(repositories, detection_scope)
    analysis_language = language_mode(analysis_languages)
    from pangea_agent.inventory.on_demand import requested_files, file_inventory, directory_overview
    expansion = deepcopy(incremental["parent_manifest"]["scope_expansion"]) if supplement else requested_files(repositories, requested_scope, analysis_language)
    if incremental and not supplement:
        roots = {r["repo_id"]: Path(r["source_root"]).resolve() for r in repositories}
        groups = {g["repo_id"]: g for g in expansion["groups"]}
        for repo, relative in incremental["changed_keys"]:
            path = (roots[repo] / relative).resolve()
            path.relative_to(roots[repo])
            if path.is_dir():
                raise ValueError(f"changed_paths 需要具体文件，不能是目录：{repo}:{relative}")
            if path.is_file() and relative not in groups[repo]["code_paths"]:
                groups[repo]["code_paths"].append(relative)
    # Query scope limits coverage ownership, not the user's authorized read boundary.
    coverage_scopes = [d.get("scope") for d in assets["coverage_diagnostics"]
                       if isinstance(d.get("scope"), dict) and (d["scope"].get("requested") or d["scope"].get("matched_dirs"))]
    filtered_by_coverage_scope = False
    if contract.get("analysis_settings", {}).get("scenario") == "coverage-analysis" and coverage_scopes and not incremental:
        from pangea_agent.documents.coverage import in_query_scopes
        for group in expansion.get("groups", []):
            owned_paths = []
            for path in group["code_paths"]:
                if in_query_scopes(path, coverage_scopes):
                    owned_paths.append(path)
                else:
                    # Keep only files already resolved from source_scope. They remain
                    # searchable/frozen references, never coverage-gap ownership.
                    filtered_by_coverage_scope = True
                    group.setdefault("context_paths", []).append(path)
                    expansion.setdefault("context_files", []).append({
                        "repo_id": group["repo_id"], "path": path,
                        "reason": "source_scope_reference",
                    })
            group["code_paths"] = owned_paths
    tool_preview = None
    tool_reference_roots = {}
    if incremental:
        from pangea_agent.inventory.test_tool_sources import inherit_test_tool_references
        tool_preview = incremental["parent_manifest"].get("test_tool_sources")
        if not supplement:
            tool_reference_roots = inherit_test_tool_references(incremental["parent_manifest"], repositories, expansion)
    elif contract.get("test_tool_sources"):
        from pangea_agent.inventory.test_tool_sources import add_test_tool_references
        tool_preview = add_test_tool_references(state["data_root"], contract, repositories, expansion)
    context_scope = list(contract.get("context_scope") or [])
    if incremental:
        # The parent's already explicit context remains readable when present;
        # deleted files are historical inputs, never current source ownership.
        context_scope = []
        for group in incremental["parent_manifest"]["scope_expansion"]["groups"]:
            repository = next(r for r in repositories if r["repo_id"] == group["repo_id"])
            owned = next(g["code_paths"] for g in expansion["groups"] if g["repo_id"] == group["repo_id"])
            for relative in group.get("context_paths", []):
                if (group["repo_id"], relative) in tool_reference_roots:
                    continue
                if relative not in owned and (Path(repository["source_root"]) / relative).is_file():
                    context_scope.append(f"{group['repo_id']}:{relative}")
    explicit_context = _explicit_context_files(
        repositories,
        context_scope,
        expansion,
    )
    if explicit_context:
        existing = {
            (item.get("repo_id"), item.get("path"))
            for item in expansion.get("context_files", [])
            if isinstance(item, dict)
        }
        new_context = [
            item for item in explicit_context
            if (item["repo_id"], item["path"]) not in existing
        ]
        expansion["context_files"] = [*expansion.get("context_files", []), *new_context]
        for group in expansion.get("groups", []):
            for item in new_context:
                if item["repo_id"] == group.get("repo_id"):
                    group.setdefault("context_paths", []).append(item["path"])
    if not any(group.get("code_paths") for group in expansion.get("groups", [])):
        if filtered_by_coverage_scope:
            requested_scopes = ", ".join(
                dict.fromkeys(str(scope.get("requested", "")).strip() for scope in coverage_scopes if scope.get("requested"))
            )
            scope_hint = f"（{requested_scopes}）" if requested_scopes else ""
            raise ValueError(
                f"用户指定范围中的源码均不在覆盖率查询目录{scope_hint}内，没有可作为补测主责的源码文件；"
                "请核对源码范围与覆盖率查询目录是否对应同一模块"
            )
        raise ValueError(
            f"用户指定范围没有可分析的 {'Lua' if analysis_language == 'lua' else 'C/C++'} 源码"
        )

    frozen_repositories = _freeze_sources(state, repositories, expansion, tool_reference_roots)
    from pangea_agent.inventory.investigation_policy import freeze_investigation, attach_investigation
    freeze_investigation(state, repositories, incremental)
    if not supplement:
        assert_scope_revision(contract, state["data_root"])
        if tool_preview is not None and not incremental:
            from pangea_agent.inventory.test_tool_sources import preview_test_tools, assert_test_tool_revision
            assert_test_tool_revision(tool_preview["scope_revision"], preview_test_tools(state["data_root"], contract["test_tool_sources"], require_directories=False))
    module_scope = list(dict.fromkeys(
        path
        for group in expansion.get("groups", [])
        for path in group.get("code_paths", [])
    ))
    inventory = file_inventory(frozen_repositories, expansion)
    # Explicit context and changed files can introduce another language even
    # when the parent's owned scope selected a single file.
    analysis_languages = sorted({f["language"] for f in inventory["files"] if f.get("language")}) or analysis_languages
    analysis_language = language_mode(analysis_languages)
    # Coverage matching needs symbols only when actual coverage records exist.
    # Pathless legacy coverage still needs global disambiguation.
    coverage_inventory = {"files": []}
    if assets["coverage_records"]:
        tool_keys = {(i["repo_id"], i["path"]) for i in expansion.get("context_files", []) if i.get("reason") == "test_tool_reference"}
        paths = [str(r.get("path", "")).replace("\\", "/") for r in assets["coverage_records"]]
        scan = build_inventory
        for repo in frozen_repositories:
            selected = [f["path"] for f in inventory["files"] if f["repo_id"] == repo["repo_id"]
                        and (f["repo_id"], f["path"]) not in tool_keys
                        and ("" in paths or any(p == f["path"] or p.endswith("/" + f["path"]) or f["path"].endswith("/" + p) for p in paths))]
            if selected:
                coverage_inventory["files"].extend(scan([repo], selected)["files"])
    coverage_match = match_coverage_records(assets["coverage_records"], coverage_inventory)
    zero_coverage = _coverage_for_owned_sources(
        relevant_zero_coverage(coverage_match),
        expansion,
    )
    if incremental:
        zero_coverage = read_json(incremental["root"] / "coverage-gaps.json")
    frozen_examples = _freeze_test_case_examples(
        state,
        incremental["examples"] if incremental else list(contract.get("test_case_examples", [])),
    )

    compact_metadata = {"analysis_languages": analysis_languages, "index_policy": "on-demand-v1", "file_count": inventory["file_count"],
                        "directories": directory_overview(inventory),
                        "context_budget": expansion["context_budget"],
                        "usage": "目录是可检索范围，不是分析义务；按目标定位文件后查询结构，不逐项排除无关文件。"}
    inputs = run_dir / "inputs"
    compact_path = inputs / "planning-metadata.json"
    write_json(compact_path, compact_metadata)
    write_json(inputs / "asset-candidates.json", assets["candidates"])
    write_json(inputs / "asset-items.json", assets["items"])
    write_json(inputs / "coverage-gaps.json", zero_coverage)
    write_json(inputs / "coverage-diagnostics.json", assets["coverage_diagnostics"])
    if scene:
        write_json(inputs / "asset-snapshots.json", assets["snapshots"])
        write_json(inputs / "coverage-match-summary.json", {
            "format_version": "coverage-match-summary-v1", "sources": assets["coverage_diagnostics"],
            "matched": coverage_match["matched"], "unmatched": coverage_match["unmatched"],
            "ambiguous": coverage_match["ambiguous"],
            "note": "按来源分别解释；空缺口不是100%覆盖，版本适用性由Agent根据输入核实。coverage_state=indeterminate 且 count=null 的分支为未判定，需单独分析，不能算明确未覆盖或已覆盖。",
        })
        if incremental and (incremental["root"] / "coverage-match-summary.json").is_file():
            previous_coverage = read_json(incremental["root"] / "coverage-match-summary.json")
            write_json(inputs / "coverage-match-summary.json", {
                **previous_coverage, "historical_reference": True,
                "parent_run_id": incremental["request"]["parent_run_id"],
                "note": "父 Run 冻结覆盖率，未经本次执行复测；需核验版本适用性。" + str(previous_coverage.get("note", "")),
            })
    write_json(inputs / "test-case-examples.json", frozen_examples)
    write_json(inputs / "inventory.json", inventory)
    source_index = {**build_source_index(inventory), "index_policy": "on-demand-v1"}
    write_json(source_first_index_path(state), source_index)
    source_manifest = {
        "workflow_version": "source-first-v1",
        "analysis_profile": contract.get("analysis_profile"),
        "analysis_language": analysis_language,
        "analysis_languages": analysis_languages,
        "file_languages": [{"repo_id": f["repo_id"], "path": f["path"], "language": f["language"]}
                           for f in inventory["files"] if f.get("language")],
        "repositories": frozen_repositories,
        "requested_scope": requested_scope,
        "source_scope": module_scope,
        "scope_expansion": expansion,
        "coverage_records": zero_coverage,
        "coverage_diagnostics": {
            "ambiguous": len(coverage_match["ambiguous"]),
            "unmatched": len(coverage_match["unmatched"]),
            "acquisitions": assets["coverage_diagnostics"],
        },
        "parse_failures_by_role": compact_metadata.get("parse_failures_by_role", {}),
        "source_index_path": str(source_first_index_path(state)),
    }
    if tool_preview is not None:
        source_manifest["test_tool_sources"] = tool_preview
    source_manifest_path = inputs / "source-manifest.json"
    if incremental:
        source_manifest["coverage_diagnostics"] = {
            **incremental["parent_manifest"].get("coverage_diagnostics", {}), "historical_reference": True,
        }
    write_json(source_manifest_path, source_manifest)
    finish_incremental(incremental, run_dir.resolve(), source_manifest)
    freeze_flow_inputs(state, source_manifest, scene)
    write_json(inputs / "source-first-plan.json", {
        "format_version": "pangea-plan-v1",
        "units": [],
        "unresolved": [],
    })

    action_id = f"{state['run_id']}:planning"
    task_path = source_first_task_path(state, "planning")
    result_path = source_first_result_path(state, "planning")
    allowed_paths = _all_scope_paths(expansion)
    owned_scope_paths = _scope_paths(expansion, "code_paths")
    reference_scope_paths = _scope_paths(expansion, "context_paths")
    planning_rubric = frozen_rubrics[f"{analysis_language}_unit_planning"]
    task = {
        "format_version": "source-first-task-v1",
        "workflow_version": "source-first-v1",
        "analysis_profile": contract.get("analysis_profile"),
        "task_type": "source_first_plan",
        "scope_policy": "target-first-v1",
        "planning_policy": "allocation-only-v1",
        "planning_io_policy": "planning-io-v1",
        "context_budget": compact_metadata["context_budget"],
        "action_id": action_id,
        "run_id": state["run_id"],
        "target": contract["target"],
        "focus": list(contract.get("focus", [])),
        "analysis_settings": dict(contract.get("analysis_settings") or {}),
        "analysis_language": analysis_language,
        "analysis_languages": analysis_languages,
        "repositories": frozen_repositories,
        "source_manifest_path": str(source_manifest_path),
        "source_index_path": str(source_first_index_path(state)),
        "inventory_path": str(inputs / "inventory.json"),
        "compact_metadata_path": str(compact_path),
        "allowed_paths": allowed_paths,
        "owned_scope_paths": owned_scope_paths,
        "reference_scope_paths": reference_scope_paths,
        "requested_scope": requested_scope,
        "effective_context_budget": contract.get("effective_context_budget"),
        "result_format": "pangea-plan-v1",
        "result_path": str(result_path),
        "rubric_paths": [planning_rubric, *(scene_rubric_paths(run_dir, scene, "planning", [], analysis_language) if scene else [])],
        "inputs": [
            *scene_task_inputs(run_dir, scene),
            *(
                [
                    _input(
                        "scene_planning_rubric" if idx == 0 else f"scene_planning_rubric_{Path(path).stem}",
                        path,
                        "场景规划职责",
                    )
                    for idx, path in enumerate(scene_rubric_paths(run_dir, scene, "planning", [], analysis_language))
                ]
                if scene
                else []
            ),
            *_example_inputs(state),
            _input("planning_metadata", compact_path, "源码结构摘要"),
            _input("asset_candidates", inputs / "asset-candidates.json", "候选结构化资料"),
            _input("coverage_gaps", inputs / "coverage-gaps.json", "Coverage 零覆盖提示"),
            _input("coverage_diagnostics", inputs / "coverage-diagnostics.json", "Coverage 查询状态、缺失来源与警告；空数据不代表没有缺口"),
            _input("methodology_catalog", inputs / "methodologies" / "catalog.json", "方法论目录"),
            _input("unit_planning_rubric", planning_rubric, "单元规划方法"),
        ],
    }
    if scene:
        task["scenario"] = scene["id"]
        task["record_contracts"] = dict(scene.get("record_contracts", {}))
    if scene and scene.get("risk_signals"):
        from pangea_agent.inventory.risk_signals import generate_summary
        summary = generate_summary(run_dir, task, analysis_language)
        compact_metadata["risk_signal_overview"] = [
            {key: f[key] for key in ("repo_id", "path", "counts")}
            for f in sorted(summary["files"], key=lambda f: (-sum(f["counts"].values()), f["repo_id"], f["path"]))[:100]]
        write_json(compact_path, compact_metadata)
        task["inputs"].append(_input("risk_signal_summary", inputs / "risk-signal-summary.json", "风险检索线索"))
    if scene and scene.get("risk_topology"):
        from pangea_agent.inventory.risk_topology_index import generate_topology_summary
        topo_summary = generate_topology_summary(run_dir, task)
        compact_metadata["risk_topology_overview"] = [
            {key: f[key] for key in ("repo_id", "path", "phase_hint", "language", "parser", "counts") if key in f}
            for f in sorted(
                topo_summary["files"],
                key=lambda f: (
                    1 if f.get("phase_hint") == "init_or_boot" else 0,
                    -int(f["counts"].get("uncleaned_exit_slices", 0)) * 20
                    - int(f["counts"].get("global_lazy_or_alloc_writes", 0)) * 20
                    - sum(f["counts"].values()),
                    f["repo_id"],
                    f["path"],
                ),
            )[:100]
        ]
        write_json(compact_path, compact_metadata)
        task["inputs"].append(_input("risk_topology_summary", inputs / "risk-topology-summary.json", "三轨 AST 拓扑结构索引"))
    if scene and scene.get("dts_feedback"):
        from pangea_agent.dts_patterns import freeze_dts_context
        dts_settings = (contract.get("analysis_settings") or {}).get("dts_context") or {}
        selected_defects = [
            item for item in assets["items"].values()
            if isinstance(item, dict) and item.get("item_type") == "historical_defect"
        ]
        freeze_dts_context(
            state["data_root"],
            run_dir,
            run_id=state["run_id"],
            scope_paths=[f"{item['repo_id']}:{item['path']}" for item in owned_scope_paths],
            requested_dts_ids=dts_settings.get("dts_ids") if isinstance(dts_settings, dict) else None,
            requested_mr_urls=dts_settings.get("mr_urls") if isinstance(dts_settings, dict) else None,
            homologous_items=dts_settings.get("homologous_dts") if isinstance(dts_settings, dict) else None,
            selected_defect_items=selected_defects,
            mcp_status=dts_settings.get("mcp_status") if isinstance(dts_settings, dict) else None,
        )
        task["inputs"].append(_input("dts_context", inputs / "dts-context.json", "冻结 DTS 故障拓扑库与同源案例"))
    attach_investigation(run_dir, task)
    attach_incremental_inputs(run_dir, task)
    attach_flow_stability_input(state, task)
    _attach_test_tool_references(task, run_directory(state))
    attach_test_capabilities(run_directory(state), task)
    write_json(task_path, task)
    initialize_result(
        result_path,
        SourceBinding(
            data_root=str(Path(state["data_root"]).resolve()),
            run_id=state["run_id"],
            action_id=action_id,
            task_id="pending",
        ),
    )
    progress = WorkflowProgress(
        run_id=state["run_id"],
        workflow_version="source-first-v1",
        # The policy belongs to this Run. Never infer consent on resume or from a parent.
        review_policy=(contract.get("analysis_settings") or {}).get("review_policy", "disabled")
        if contract.get("analysis_profile") == "behavior-test-v2" else "disabled",
        runtime_commit=contract.get("runtime_commit"),
        model_id=contract.get("model_id"),
        effective_context_budget=contract.get("effective_context_budget"),
        stage="planning",
    )
    add_action(progress, ActionState(
        action_id=action_id,
        action="dispatch_agent",
        role="planning",
        stage="unit_planning",
        task_path=str(task_path),
    ))
    save_progress(state, progress)
    return {
        **state,
        "workflow_version": "source-first-v1",
        "repositories": frozen_repositories,
        "module_scope": module_scope,
        "scope_expansion": expansion,
        "inventory": inventory,
        "source_manifest": source_manifest,
        "coverage_report": {"matched": zero_coverage, "ambiguous": [], "unmatched": []},
        "lifecycle_status": progress.lifecycle_status,
        "stage": progress.stage,
        "agent_actions": [progress.actions[action_id].model_dump(mode="json")],
    }


def _load_notes_action(state: PangeaState, action: ActionState):
    task = read_json(Path(action.task_path))
    result_path = task.get("result_path")
    if not isinstance(result_path, str) or not result_path:
        raise ValueError(f"source-first task 缺少 result_path：{action.action_id}")
    return task, read_result(Path(result_path))


def _planning_units(state: PangeaState, action: ActionState, task: dict, result) -> list[dict]:
    """Extract explicit unit handles; no Python inference or source splitting."""

    from pangea_agent.inventory.on_demand import read_index
    index = read_index(run_directory(state))
    units_by_id: dict[str, dict] = {}
    order: list[str] = []
    latest_records = {}
    for record in active_records(result):
        if record.kind != "unit_plan" or not isinstance(record.body, dict):
            continue
        relations = record.relates_to if isinstance(record.relates_to, list) else []
        unit_id = str(record.body.get("unit_id") or (relations[0] if relations else record.record_id))
        latest_records[unit_id] = record
    for record in latest_records.values():
        body, selection_issues = expand_owned_files(record.body, index, task.get("owned_scope_paths", []))
        if selection_issues:
            return []
        relations = record.relates_to if isinstance(record.relates_to, list) else []
        unit_id = str(body.get("unit_id") or (relations[0] if relations else record.record_id))
        owned = body.get("owned_regions", [])
        if not isinstance(owned, list) or not owned:
            # Preserve the original record.  The missing unit handle is a
            # planning incompleteness, not a semantic guess by Python.
            continue
        context = body.get("context_regions", [])
        if unit_id not in units_by_id:
            order.append(unit_id)
        units_by_id[unit_id] = {
            "unit_id": unit_id,
            "title": str(body.get("title") or unit_id),
            **({"risk_track": str(body["risk_track"]).strip()} if isinstance(body.get("risk_track"), str) and body["risk_track"].strip() else {}),
            **({"risk_lenses": body["risk_lenses"]} if "risk_lenses" in body else {}),
            "owned_regions": owned,
            "context_regions": context if isinstance(context, list) else [],
            "purpose": str(body.get("purpose") or ""),
            "context_files": [
                str(item) for item in body.get("context_files", [])
            ] if isinstance(body.get("context_files", []), list) else [],
            "coverage_ids": [
                str(item) for item in body.get("coverage_ids", [])
            ] if isinstance(body.get("coverage_ids", []), list) else [],
            "asset_item_ids": [
                str(item) for item in body.get("asset_item_ids", [])
            ] if isinstance(body.get("asset_item_ids", []), list) else [],
            "methodology_ids": [
                str(item) for item in body.get(
                    "methodology_ids", body.get("mechanism_ids", [])
                )
            ] if isinstance(
                body.get("methodology_ids", body.get("mechanism_ids", [])), list
            ) else [],
            "plan_record_id": record.record_id,
        }
    return [units_by_id[unit_id] for unit_id in order if unit_id in units_by_id]


def _region_lookup(state: PangeaState) -> dict[str, dict]:
    from pangea_agent.inventory.on_demand import read_index
    index = read_index(run_directory(state))
    return {
        str(region["region_id"]): region
        for file in index.get("files", [])
        if isinstance(file, dict)
        for region in file.get("regions", [])
        if isinstance(region, dict) and region.get("region_id")
    }


def _region_ref(value: Any, lookup: dict[str, dict]) -> dict:
    if isinstance(value, str):
        region_id = value
    elif isinstance(value, dict):
        region_id = value.get("region_id")
    else:
        raise ValueError("owned_regions 中的区域引用必须是 region_id 或 object")
    region = lookup.get(str(region_id))
    if region is None:
        raise ValueError(f"Planning 引用了未知 source region：{region_id}")
    return region


def _unit_paths(unit: dict, lookup: dict[str, dict]) -> tuple[list[dict], list[dict]]:
    owned = [_region_ref(item, lookup) for item in unit["owned_regions"]]
    context = [_region_ref(item, lookup) for item in unit.get("context_regions", [])]
    return owned, context


def _unit_context_files(
    unit: dict,
    all_paths: list[dict[str, str]],
    related_files: set[tuple[str, str]] | None = None,
) -> tuple[list[dict[str, str]], list[str]]:
    """Resolve only planner-selected files already present in frozen scope."""

    available = {
        (str(item["repo_id"]), str(item["path"]).replace("\\", "/")): item
        for item in all_paths
        if isinstance(item, dict) and item.get("repo_id") and item.get("path")
    }
    by_path: dict[str, list[dict[str, str]]] = {}
    for (_repo_id, path), item in available.items():
        by_path.setdefault(path, []).append(item)

    resolved: list[dict[str, str]] = []
    unresolved: list[str] = []
    seen: set[tuple[str, str]] = set()
    for raw in unit.get("context_files", []):
        value = str(raw).strip().replace("\\", "/")
        matches: list[dict[str, str]] = []
        if ":" in value:
            repo_id, path = value.split(":", 1)
            item = available.get((repo_id, path))
            # A supplemental reference must name its repository. A bare
            # filename keeps the original scope's meaning even on collisions.
            if item is None and related_files and (repo_id, path) in related_files:
                item = {"repo_id": repo_id, "path": path}
            if item is not None:
                matches = [item]
        else:
            matches = by_path.get(value, [])
        if len(matches) != 1:
            unresolved.append(value)
            continue
        item = matches[0]
        pair = (item["repo_id"], item["path"])
        if pair not in seen:
            seen.add(pair)
            resolved.append(item)
    return resolved, unresolved


def _required_direct_context_files(manifest: dict) -> list[str]:
    """Return frozen direct dependencies every Analysis unit may inspect.

    Scope expansion has already established these as direct definitions or
    inline dependencies of the requested source.  Exposing them does not
    assign ownership or infer a semantic conclusion.
    """

    result: list[str] = []
    seen: set[tuple[str, str]] = set()
    for item in manifest.get("scope_expansion", {}).get("context_files", []):
        if not isinstance(item, dict):
            continue
        reason = str(item.get("reason") or "")
        if not reason.startswith(("direct_callee_definition:", "direct_inline_dependency:")):
            continue
        repo_id = str(item.get("repo_id") or "")
        path = str(item.get("path") or "").replace("\\", "/")
        pair = (repo_id, path)
        if not repo_id or not path or pair in seen:
            continue
        seen.add(pair)
        result.append(f"{repo_id}:{path}")
    return result


def _make_analysis_actions(state: PangeaState, progress: WorkflowProgress, units: list[dict], plan_task: dict, planning_result=None) -> None:
    scene = frozen_scene(run_directory(state), state["task_contract"])
    lookup = _region_lookup(state)
    source_manifest_path = plan_task["source_manifest_path"]
    source_index_path = plan_task["source_index_path"]
    manifest = read_json(Path(source_manifest_path))
    all_paths = _all_scope_paths(manifest.get("scope_expansion", {}))
    related = set(plan_task.get("related_repositories") or [])
    related_files = set()
    supplemental = run_directory(state) / "inputs/source-supplemental.json"
    if related and long_path(supplemental).is_file():
        related_files = {
            (entry["repo_id"], entry["path"])
            for entry in read_json(supplemental)["files"] if entry["repo_id"] in related
        }
    # Reference choices belong to this unit's Planner, not the Run-wide union.
    required_direct_context_files = (
        [] if plan_task.get("context_budget", {}).get("policy") in {"automatic-references-v1", "on-demand-v1"}
        else _required_direct_context_files(manifest)
    )
    frozen_rubrics = {
        path.stem: str(path)
        for path in (run_directory(state) / "inputs" / "methodologies" / "builtin").glob("*.md")
    }
    blueprint_path = run_directory(state) / "inputs" / "risk-blueprint.json"
    if (
        scene
        and (scene.get("record_contracts") or {}).get("blueprint") == "risk-blueprint-v1"
        and planning_result is not None
    ):
        latest_bp = next(
            (
                record.body
                for record in reversed(active_records(planning_result))
                if record.kind == "note"
                and isinstance(record.body, dict)
                and record.body.get("format_version") == "risk-blueprint-v1"
            ),
            None,
        )
        if latest_bp is not None:
            write_json(blueprint_path, latest_bp)
    for unit in units:
        key = _safe_key(unit["unit_id"])
        action_id = f"{state['run_id']}:analysis:{unit['unit_id']}"
        owned, context = _unit_paths(unit, lookup)
        context_file_request = {
            **unit,
            "context_files": list(dict.fromkeys([
                *unit.get("context_files", []),
                *required_direct_context_files,
            ])),
        }
        context_files, unresolved_context_files = _unit_context_files(
            context_file_request, all_paths, related_files
        )
        allowed = []
        seen: set[tuple[str, str]] = set()
        for region in [*owned, *context]:
            pair = (str(region["repo_id"]), str(region["path"]))
            if pair not in seen:
                allowed.append({"repo_id": pair[0], "path": pair[1]})
                seen.add(pair)
        for item in context_files:
            pair = (item["repo_id"], item["path"])
            if pair not in seen:
                allowed.append(item)
                seen.add(pair)
        # The Agent decides region ownership; context is explicit and can be
        # shared.  Unknown or outside-range handles were rejected above.
        result_path = source_first_result_path(state, "analysis", key)
        task_path = source_first_task_path(state, "analysis", key)
        analysis_profile = state["task_contract"].get("analysis_profile")
        allowed = _analysis_allowed_paths(
            analysis_profile,
            manifest.get("scope_expansion", {}),
            allowed,
        )
        unit_languages = scoped_languages(manifest, [*owned, *context, *context_files])
        rubric_names = _analysis_rubric_names(
            analysis_profile,
            plan_task.get("analysis_language", "c_cpp"),
            unit.get("methodology_ids", []),
            analysis_languages=unit_languages,
        )
        task = {
            "format_version": "source-first-task-v1",
            "workflow_version": "source-first-v1",
            "analysis_profile": analysis_profile,
            "analysis_io_policy": "analysis-io-v1",
            "task_type": "source_first_analysis",
            "action_id": action_id,
            "run_id": state["run_id"],
            "target": state["task_contract"]["target"],
            "focus": list(state["task_contract"].get("focus", [])),
            "analysis_settings": dict(state["task_contract"].get("analysis_settings") or {}),
            "analysis_language": language_mode(unit_languages),
            "analysis_languages": unit_languages,
            "unit_id": unit["unit_id"],
            **({"risk_track": unit["risk_track"]} if "risk_track" in unit else {}),
            "title": unit["title"],
            "purpose": unit["purpose"],
            "owned_regions": owned,
            "context_regions": context,
            "context_files": context_files,
            "required_direct_context_files": required_direct_context_files,
            "unresolved_context_files": unresolved_context_files,
            "coverage_ids": unit.get("coverage_ids", []),
            "asset_item_ids": unit.get("asset_item_ids", []),
            "methodology_ids": unit.get("methodology_ids", []),
            "allowed_paths": allowed,
            "all_scope_paths": all_paths,
            "source_manifest_path": source_manifest_path,
            "source_index_path": source_index_path,
            "selected_inputs_path": str(run_directory(state) / "inputs" / "test-case-examples.json"),
            "effective_context_budget": state["task_contract"].get("effective_context_budget"),
            "result_path": str(result_path),
            "rubric_paths": [
                frozen_rubrics[name]
                for name in rubric_names
                if name in frozen_rubrics
            ],
        }
        task["inputs"] = [
            _input("selected_inputs", run_directory(state) / "inputs" / "test-case-examples.json", "用户用例示例"),
            *_example_inputs(state),
            _input("asset_items", run_directory(state) / "inputs" / "asset-items.json", "已选结构化资料"),
            _input("coverage_gaps", run_directory(state) / "inputs" / "coverage-gaps.json", "Coverage 零覆盖提示"),
            *([_input("coverage_diagnostics", run_directory(state) / "inputs" / "coverage-diagnostics.json", "Coverage 查询状态、缺失来源与警告；空数据不代表没有缺口")]
              if (run_directory(state) / "inputs" / "coverage-diagnostics.json").is_file() else []),
            *[
                _input(f"rubric_{'user_' if Path(path).parent.name == 'user' else ''}{Path(path).stem}", path, f"方法论 {Path(path).stem}")
                for path in task["rubric_paths"]
            ],
        ]
        if scene:
            task["scenario"] = scene["id"]
            task["record_contracts"] = dict(scene.get("record_contracts", {}))
            task["rubric_paths"] = scene_rubric_paths(run_directory(state), scene, "analysis", unit.get("methodology_ids", []), task["analysis_language"], task["analysis_languages"])
            task["inputs"] = [item for item in task["inputs"] if not item["input_id"].startswith("rubric_")]
            task["inputs"].extend(scene_task_inputs(run_directory(state), scene))
            task["inputs"].extend(_input(f"rubric_{'user_' if Path(path).parent.name == 'user' else ''}{Path(path).stem}", path, f"方法论 {Path(path).stem}") for path in task["rubric_paths"])
        if scene and scene.get("risk_signals"):
            from pangea_agent.inventory.risk_signals import generate_unit
            task["risk_lenses"] = unit.get("risk_lenses", [])
            signal_path = generate_unit(run_directory(state), task, key)
            task["inputs"].append(_input("unit_risk_signals", signal_path, "本单元风险检索线索"))
        if scene and scene.get("risk_topology"):
            from pangea_agent.inventory.risk_topology_index import generate_track_topology
            topo_path = generate_track_topology(run_directory(state), task, unit.get("risk_track") or "all", key)
            task["inputs"].append(_input("track_topology", topo_path, "本单元分轨 AST 拓扑结构索引"))
        if scene and scene.get("dts_feedback"):
            dts_path = run_directory(state) / "inputs" / "dts-context.json"
            if dts_path.is_file():
                task["inputs"].append(_input("dts_context", dts_path, "冻结 DTS 故障拓扑库与同源案例"))
        if blueprint_path.is_file():
            task["inputs"].append(_input("risk_blueprint", blueprint_path, "全局风险四轨底图"))
        if plan_task.get("planning_policy") == "allocation-only-v1" and planning_result is not None:
            from pangea_agent.graph.planning_handoff import unit_handoff
            handoff_path = run_directory(state) / "inputs" / "planning-handoff" / f"{key}.json"
            write_json(handoff_path, unit_handoff(planning_result, units, unit))
            task["planning_policy"] = plan_task["planning_policy"]
            task["inputs"].append(_input("planning_handoff", handoff_path, "规划交接：主责、相关证据与待核实边界；不是分析结论"))
        from pangea_agent.inventory.investigation_policy import attach_investigation
        attach_investigation(run_directory(state), task)
        attach_incremental_inputs(run_directory(state), task)
        attach_flow_stability_input(state, task)
        _attach_test_tool_references(task, run_directory(state))
        attach_test_capabilities(run_directory(state), task)
        write_json(task_path, task)
        initialize_result(
            result_path,
            SourceBinding(
                data_root=str(Path(state["data_root"]).resolve()),
                run_id=state["run_id"],
                action_id=action_id,
                task_id="pending",
            ),
        )
        add_action(progress, ActionState(
            action_id=action_id,
            action="dispatch_agent",
            role="analysis",
            stage="unit_analysis",
            task_path=str(task_path),
        ))


def _prepare_review(state: PangeaState, progress: WorkflowProgress) -> None:
    # The Reviewer is a newly dispatched task; the host binds it before any
    # source/result operation.  The comparison continuation reuses this ID.
    fast = (state["task_contract"].get("analysis_settings") or {}).get("mode") == "speed"
    scene = frozen_scene(run_directory(state), state["task_contract"])
    action_id = f"{state['run_id']}:review"
    task_path = source_first_task_path(state, "review")
    result_path = source_first_result_path(state, "review")
    manifest = read_json(run_directory(state) / "inputs" / "source-manifest.json")
    frozen_rubrics = {
        path.stem: str(path)
        for path in (run_directory(state) / "inputs" / "methodologies" / "builtin").glob("*.md")
    }
    analysis_profile = state["task_contract"].get("analysis_profile")
    review_rubric_names = _analysis_rubric_names(
        analysis_profile,
        manifest.get("analysis_language", "c_cpp"),
        analysis_languages=manifest.get("analysis_languages"),
    )
    if analysis_profile == "behavior-test-v1" and "behavior_test_review" in frozen_rubrics:
        review_rubric_names = ["behavior_test_review", *[name for name in review_rubric_names if name != "behavior_test_generation"]]
    review_rubrics = [
        frozen_rubrics[name]
        for name in review_rubric_names
        if name in frozen_rubrics
    ]
    plan = read_json(run_directory(state) / "inputs" / "source-first-plan.json")
    if scene:
        review_rubrics = scene_rubric_paths(run_directory(state), scene, "review", [
            name for unit in plan.get("units", []) for name in unit.get("methodology_ids", [])], manifest.get("analysis_language", "c_cpp"), manifest.get("analysis_languages"))
    review_owned = _scope_paths(manifest.get("scope_expansion", {}), "code_paths")
    review_regions = []
    if plan.get("scope_policy") == "target-first-v1":
        lookup = _region_lookup(state)
        review_regions = [_region_ref(region, lookup) for unit in plan.get("units", []) for region in unit.get("owned_regions", [])]
        review_owned = list({(item["repo_id"], item["path"]): {"repo_id": item["repo_id"], "path": item["path"]} for item in review_regions}.values())
    task = {
        "format_version": "source-first-task-v1",
        "workflow_version": "source-first-v1",
        "analysis_profile": analysis_profile,
        "scope_policy": plan.get("scope_policy", "full-owned-v1"),
        "owned_regions": review_regions,
        "task_type": "source_first_review",
        "review_stage": "comparison_review" if fast else "independent_review",
        "review_mode": "speed" if fast else "depth",
        "action_id": action_id,
        "run_id": state["run_id"],
        "target": state["task_contract"]["target"],
        "focus": list(state["task_contract"].get("focus", [])),
        "analysis_settings": dict(state["task_contract"].get("analysis_settings") or {}),
        "analysis_language": manifest.get("analysis_language", "c_cpp"),
        "analysis_languages": manifest.get("analysis_languages", [manifest.get("analysis_language", "c_cpp")]),
        "source_manifest_path": str(run_directory(state) / "inputs" / "source-manifest.json"),
        "source_index_path": str(source_first_index_path(state)),
        "allowed_paths": _all_scope_paths(manifest.get("scope_expansion", {})),
        "owned_scope_paths": review_owned,
        "reference_scope_paths": _scope_paths(manifest.get("scope_expansion", {}), "context_paths"),
        "effective_context_budget": state["task_contract"].get("effective_context_budget"),
        "result_path": str(result_path),
        "rubric_paths": review_rubrics,
        "inputs": [
            _input("unit_plan", run_directory(state) / "inputs" / "source-first-plan.json", "中性单元计划"),
            _input("selected_inputs", run_directory(state) / "inputs" / "test-case-examples.json", "用户用例示例"),
            *_example_inputs(state),
            _input("asset_items", run_directory(state) / "inputs" / "asset-items.json", "已选结构化资料"),
            _input("coverage_gaps", run_directory(state) / "inputs" / "coverage-gaps.json", "Coverage 零覆盖提示"),
            *([_input("coverage_diagnostics", run_directory(state) / "inputs" / "coverage-diagnostics.json", "Coverage 查询状态、缺失来源与警告；空数据不代表没有缺口")]
              if (run_directory(state) / "inputs" / "coverage-diagnostics.json").is_file() else []),
            *[
                _input(f"rubric_{'user_' if Path(path).parent.name == 'user' else ''}{Path(path).stem}", path, f"方法论 {Path(path).stem}")
                for path in review_rubrics
            ],
        ],
    }
    if fast:
        version_path, version_id = _write_comparison_version_set(state, progress, None)
        task.update(version_set_path=str(version_path), version_set_id=version_id)
    if scene:
        task["scenario"] = scene["id"]
        task["record_contracts"] = dict(scene.get("record_contracts", {}))
        task["inputs"].extend(scene_task_inputs(run_directory(state), scene))
        if scene.get("risk_signals"):
            task["inputs"].append(_input("risk_signal_summary", run_directory(state) / "inputs/risk-signal-summary.json", "风险检索线索"))
            task["inputs"].extend(_input(f"risk_signals_{_safe_key(u['unit_id'])}", run_directory(state) / "inputs/risk-signals" / f"{_safe_key(u['unit_id'])}.json", "单元风险检索线索") for u in plan.get("units", []))
    attach_incremental_inputs(run_directory(state), task)
    attach_flow_stability_input(state, task)
    attach_flow_comparison(state, task)
    _attach_test_tool_references(task, run_directory(state))
    attach_test_capabilities(run_directory(state), task)
    write_json(task_path, task)
    initialize_result(
        result_path,
        SourceBinding(
            data_root=str(Path(state["data_root"]).resolve()),
            run_id=state["run_id"],
            action_id=action_id,
            task_id="pending",
        ),
    )
    add_action(progress, ActionState(
        action_id=action_id,
        action="dispatch_agent",
        role="review",
        stage="comparison_review" if fast else "independent_review",
        task_path=str(task_path),
    ))


def _write_comparison_version_set(
    state: PangeaState,
    progress: WorkflowProgress,
    review_action: ActionState | None,
) -> tuple[Path, str]:
    """Freeze the exact accepted revisions that comparison may inspect."""

    entries: list[dict[str, Any]] = []
    for action in progress.actions.values():
        if action.role != "analysis" or action.status != "accepted":
            continue
        task = read_json(Path(action.task_path))
        result_path = task.get("result_path")
        if not isinstance(result_path, str) or not action.task_id:
            raise ValueError(f"accepted analysis action 缺少绑定结果：{action.action_id}")
        result = read_result(Path(result_path))
        if (run_directory(state) / "inputs/flow-stability.json").is_file() and (
            progress.accepted_revisions.get(action.action_id) != result.revision
            or result.binding.run_id != state["run_id"] or result.binding.action_id != action.action_id
            or result.binding.task_id != action.task_id
            or Path(result.binding.data_root).resolve() != Path(state["data_root"]).resolve()
        ):
            raise ValueError(f"流程对照输入与已接受修订或身份绑定不一致：{action.action_id}")
        entries.append({
            "role": "analysis",
            "unit_id": task.get("unit_id"),
            "action_id": action.action_id,
            "task_id": action.task_id,
            "result_path": result_path,
            "revision": result.revision,
        })
    if review_action is not None:
        if review_action.status != "accepted" or not review_action.task_id:
            raise ValueError("independent review 尚未绑定并接受，不能生成 comparison version set")
        review_task = read_json(Path(review_action.task_path))
        review_result_path = review_task.get("result_path")
        if not isinstance(review_result_path, str):
            raise ValueError("independent review 缺少 result_path")
        review_result = read_result(Path(review_result_path))
        entries.append({
            "role": "independent_review",
            "action_id": review_action.action_id,
            "task_id": review_action.task_id,
            "result_path": review_result_path,
            "revision": review_result.revision,
        })
    identity = {
        "run_id": state["run_id"],
        "workflow_version": "source-first-v1",
        "entries": entries,
    }
    version_set_id = "vs-" + hashlib.sha256(
        json.dumps(
            identity,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()[:24]
    payload = {
        "format_version": "pangea-version-set-v1",
        "version_set_id": version_set_id,
        **identity,
    }
    path = source_first_version_set_path(state, "comparison")
    if path.is_file():
        existing = read_json(path)
        if existing != payload:
            raise ValueError("comparison version set 已存在且内容不一致，拒绝覆盖")
    else:
        write_json(path, payload)
    return path, version_set_id


def review_correction_routes(result, known_unit_ids: set[str]) -> tuple[str | None, dict[str, list], list[str]]:
    """Resolve the Reviewer's explicit selection using existing finding bindings."""

    records = active_records(result)
    decision = next((
        record.body for record in reversed(records)
        if record.kind == "review_decision" and isinstance(record.body, dict)
    ), {})
    disposition = decision.get("disposition")
    warnings: list[str] = []
    if not isinstance(disposition, str) or disposition not in {"pass", "unresolved", "finding"}:
        warnings.append("review_decision 尚无可读取的质量结论")
        disposition = None
    findings = {record.record_id: record for record in records if record.kind == "finding"}
    routes: dict[str, list] = {}
    if "correction_record_ids" in decision:
        selected = decision["correction_record_ids"]
        if not isinstance(selected, list):
            return disposition, routes, [*warnings, "correction_record_ids 必须是 record_id 数组；原值已保留"]
        for record_id in selected:
            record = findings.get(record_id) if isinstance(record_id, str) else None
            if record is None:
                warnings.append(f"correction_record_ids 未指向当前有效 finding：{record_id!r}")
                continue
            units = record.relates_to
            if not isinstance(units, list) or not units:
                warnings.append(f"修正记录 {record_id} 尚无有效单元绑定")
                continue
            for unit_id in units:
                if not isinstance(unit_id, str) or unit_id not in known_unit_ids:
                    warnings.append(f"修正记录 {record_id} 的单元绑定不可用：{unit_id!r}")
                    continue
                targets = routes.setdefault(unit_id, [])
                if record not in targets:
                    targets.append(record)
    else:
        # Existing saved decisions explicitly selected units before record IDs
        # became the client contract. Preserve that recorded route on resume.
        units = decision.get("closure_units", [])
        if not isinstance(units, list):
            return disposition, routes, [*warnings, "closure_units 必须是 unit_id 数组；原值已保留"]
        for unit_id in units:
            if not isinstance(unit_id, str) or unit_id not in known_unit_ids:
                warnings.append(f"closure_units 的单元绑定不可用：{unit_id!r}")
                continue
            related = [
                record for record in findings.values()
                if isinstance(record.relates_to, list) and unit_id in record.relates_to
            ]
            if related:
                routes[unit_id] = related
            else:
                warnings.append(f"closure_units 的单元 {unit_id} 尚无当前有效 finding 绑定")
        if disposition == "finding" and not units:
            warnings.append("review_decision 声明 finding，但尚未明确选择修正记录或单元")
    if disposition == "finding" and not routes:
        warnings.append(
            "review_decision.disposition=finding，但 correction_record_ids/closure_units "
            "未形成任何有效修正路由；请同一 Reviewer 在当前回合选择当前有效 finding "
            "及其有效单元绑定，或自行撤回修正结论为 pass/unresolved。Python 不代选记录"
        )
    return disposition, routes, warnings


def _source_first_advance(state: PangeaState, progress: WorkflowProgress) -> PangeaState:
    from pangea_agent.graph.review_policy import retire_model_reviews
    retire_model_reviews(state, progress)
    # Accept completed closures independently; paused siblings must still block
    # automatic finalization, but never hide another unit's successful writes.
    if progress.stage == "closing":
        for action in progress.actions.values():
            if action.role == "closure" and action.status == "settled":
                _task, result = _load_notes_action(state, action)
                action.status = "accepted"
                unit_id = action.action_id.rsplit(":", 1)[-1]
                if unit_id not in progress.completed_closure_units:
                    progress.completed_closure_units.append(unit_id)
                progress.accepted_revisions[action.action_id] = result.revision
        closures = [a for a in progress.actions.values() if a.role == "closure"]
        if closures and all(a.status == "accepted" for a in closures):
            progress.quality_status = "UNRESOLVED"
            progress.stage = "reporting"
        save_progress(state, progress)
    current = [action for action in progress.actions.values() if action.status in {"pending", "dispatched", "settled", "paused"} and not action.review_skipped]
    if not current or any(action.status != "settled" for action in current):
        return {**state, "ready_to_finalize": progress.stage == "reporting", "lifecycle_status": progress.lifecycle_status, "stage": progress.stage, "agent_actions": [
            action.model_dump(mode="json") for action in current if action.status == "pending"
        ]}
    if progress.stage == "planning":
        action = next(action for action in current if action.role == "planning")
        timing_identity = {"action_id": action.action_id, "task_id": action.task_id,
                           "execution_id": action.execution_id}
        with runtime_timing(state["data_root"], state["run_id"], timing_identity, "planning_advance", "load_and_expand_plan"):
            task, result = _load_notes_action(state, action)
            units = _planning_units(state, action, task, result)
        plan_unresolved: list[dict[str, Any]] = []
        if not units:
            # A completed notes shell with no explicit dispatchable unit is
            # transport-valid but cannot safely schedule analysis.  Preserve
            # the notes and finish as UNRESOLVED/attention instead of
            # inferring a split or discarding the Agent's body.
            plan_unresolved.append({
                "kind": "planning_unit_handles_missing",
                "message": "Planning 未提供带 owned_regions 的可调度单元；原文已保留",
                "record_ids": [record.record_id for record in result.records],
            })
        with runtime_timing(state["data_root"], state["run_id"], timing_identity, "planning_advance", "freeze_plan"):
            write_json(run_directory(state) / "inputs" / "source-first-plan.json", {
                "format_version": "pangea-plan-v1",
                "revision": result.revision,
                "scope_policy": task.get("scope_policy", "full-owned-v1"),
                "scope_notes": [record.body for record in active_records(result) if record.kind in {"note", "summary", "unresolved"}],
                "units": units,
                "unresolved": plan_unresolved,
            })
        if not units:
            action.action = "continue_agent"
            action.status = "pending"
            action.error = plan_unresolved[0]["message"]
            save_progress(state, progress)
            return {**state, "lifecycle_status": progress.lifecycle_status, "stage": progress.stage,
                    "agent_actions": [action.model_dump(mode="json")]}
        progress.actions[action.action_id].status = "accepted"
        progress.accepted_revisions[action.action_id] = result.revision
        with runtime_timing(state["data_root"], state["run_id"], timing_identity, "planning_advance", "create_analysis_tasks"):
            _make_analysis_actions(state, progress, units, task, result)
        progress.stage = "analyzing"
        save_progress(state, progress)
        return {**state, "lifecycle_status": progress.lifecycle_status, "stage": progress.stage, "agent_actions": [
            action.model_dump(mode="json") for action in progress.actions.values() if action.status == "pending"
        ]}
    if progress.stage == "analyzing":
        for action in current:
            if action.role == "analysis":
                action.status = "accepted"
                if action.action_id.rsplit(":", 1)[-1] not in progress.completed_analysis_units:
                    progress.completed_analysis_units.append(action.action_id.rsplit(":", 1)[-1])
                try:
                    result = read_result(read_json(Path(action.task_path))["result_path"])
                    progress.accepted_revisions[action.action_id] = result.revision
                except (OSError, ValueError, KeyError):
                    progress.accepted_revisions[action.action_id] = 0
        if progress.review_policy == "disabled":
            progress.quality_status = "UNRESOLVED"
            progress.stage = "reporting"
            save_progress(state, progress)
            return {**state, "ready_to_finalize": True, "lifecycle_status": progress.lifecycle_status,
                    "stage": progress.stage, "review_policy": "disabled", "agent_actions": []}
        _prepare_review(state, progress)
        progress.stage = "reviewing"
        save_progress(state, progress)
        return {**state, "lifecycle_status": progress.lifecycle_status, "stage": progress.stage, "agent_actions": [
            action.model_dump(mode="json") for action in progress.actions.values() if action.status == "pending"
        ]}
    if progress.stage == "reviewing":
        independent_actions = [
            action for action in current
            if action.role == "review" and action.stage == "independent_review"
        ]
        if independent_actions:
            review_action = independent_actions[0]
            _task, _result = _load_notes_action(state, review_action)
            review_action.status = "accepted"
            progress.accepted_revisions[review_action.action_id] = _result.revision
            version_set_path, version_set_id = _write_comparison_version_set(
                state, progress, review_action
            )
            comparison_action_id = f"{state['run_id']}:comparison-review"
            comparison_task_path = source_first_task_path(state, "comparison")
            comparison_result_path = source_first_result_path(state, "comparison")
            review_task = read_json(Path(review_action.task_path))
            comparison_task = {
                **review_task,
                "task_type": "source_first_review",
                "review_stage": "comparison_review",
                "action_id": comparison_action_id,
                "version_set_id": version_set_id,
                "version_set_path": str(version_set_path),
                "result_path": str(comparison_result_path),
            }
            # Historical results and the flow baseline become available only
            # after this same Reviewer's independent assessment was accepted.
            if (run_directory(state) / "inputs/flow-stability.json").is_file():
                attach_incremental_inputs(run_directory(state), comparison_task)
            attach_flow_comparison(state, comparison_task)
            _attach_test_tool_references(comparison_task, run_directory(state))
            attach_test_capabilities(run_directory(state), comparison_task)
            write_json(comparison_task_path, comparison_task)
            initialize_result(
                comparison_result_path,
                SourceBinding(
                    data_root=str(Path(state["data_root"]).resolve()),
                    run_id=state["run_id"],
                    action_id=comparison_action_id,
                    task_id="pending",
                ),
            )
            add_action(progress, ActionState(
                action_id=comparison_action_id,
                action="continue_agent",
                role="review",
                stage="comparison_review",
                task_path=str(comparison_task_path),
                task_id=review_action.task_id,
            ))
            save_progress(state, progress)
            return {**state, "lifecycle_status": progress.lifecycle_status, "stage": progress.stage, "agent_actions": [
                action.model_dump(mode="json") for action in progress.actions.values() if action.status == "pending"
            ]}

        comparison_actions = [
            action for action in current
            if action.role == "review" and action.stage == "comparison_review"
        ]
        if not comparison_actions:
            raise ValueError("reviewing 阶段没有可接受的 Reviewer action")
        comparison_action = comparison_actions[0]
        _task, result = _load_notes_action(state, comparison_action)
        known_analysis = {
            action.action_id.rsplit(":", 1)[-1]: action
            for action in progress.actions.values()
            if action.role == "analysis"
        }
        disposition, correction_routes, routing_warnings = review_correction_routes(
            result, set(known_analysis)
        )
        closure_origins = {}
        for unit_id in correction_routes:
            origin = known_analysis[unit_id]
            if not origin.task_id or origin.task_id == "pending":
                raise ValueError(f"closure 原 worker 缺少真实 task_id：{origin.action_id}")
            binding, run_dir, _action, original_task = resolve_binding(
                state["data_root"], state["run_id"], origin.action_id, origin.task_id
            )
            for field, expected in (
                ("run_id", state["run_id"]), ("action_id", origin.action_id), ("unit_id", unit_id)
            ):
                if original_task.get(field) != expected:
                    raise ValueError(f"closure 原 task.{field} 与绑定不一致：{origin.action_id}")
            original_result_path = original_task.get("result_path")
            if not isinstance(original_result_path, str) or not original_result_path:
                raise ValueError(f"closure 原 task 缺少 result_path：{origin.action_id}")
            result_file = Path(original_result_path).resolve()
            if not result_file.is_relative_to(run_dir):
                raise ValueError(f"closure 原 result_path 越出当前 Run 数据边界：{origin.action_id}")
            original = read_result(result_file)
            for field in ("data_root", "run_id", "action_id", "task_id"):
                actual = getattr(original.binding, field)
                expected = getattr(binding, field)
                if field == "data_root":
                    actual, expected = Path(actual).resolve(), Path(expected).resolve()
                if actual != expected:
                    raise ValueError(f"closure 原 result binding.{field} 与绑定不一致：{origin.action_id}")
            closure_origins[unit_id] = (origin, original_task, original_result_path, original)
        comparison_action.status = "accepted"
        progress.accepted_revisions[comparison_action.action_id] = result.revision
        progress.quality_status = (
            "PASS" if disposition == "pass" and not routing_warnings and not correction_routes
            else "UNRESOLVED"
        )
        progress.degradations.extend({
            "kind": "source_first_correction_routing",
            "message": message,
        } for message in routing_warnings)
        if correction_routes:
            progress.degradations.append({
                "kind": "source_first_review_finding",
                "record_ids": sorted({
                    record.record_id
                    for records in correction_routes.values()
                    for record in records
                }),
            })
        if not correction_routes:
            progress.stage = "reporting"
            save_progress(state, progress)
            return {**state, "ready_to_finalize": True, "lifecycle_status": progress.lifecycle_status, "stage": progress.stage, "agent_actions": []}

        for unit_id, selected_findings in correction_routes.items():
            origin, original_task, original_result_path, original = closure_origins[unit_id]
            closure_action_id = f"{state['run_id']}:closure:{unit_id}"
            closure_task_path = source_first_task_path(state, "closure", _safe_key(unit_id))
            closure_result_path = source_first_result_path(state, "closure", _safe_key(unit_id))
            correction_records = [
                record.model_dump(mode="json")
                for record in selected_findings
            ]
            correction_path = (
                run_directory(state)
                / "inputs"
                / f"closure-corrections-{_safe_key(unit_id)}.json"
            )
            write_json(correction_path, {
                "format_version": "source-first-closure-corrections-v1",
                "run_id": state["run_id"],
                "unit_id": unit_id,
                "records": correction_records,
            })
            closure_task = {
                **original_task,
                "task_type": "source_first_closure",
                "action_id": closure_action_id,
                "original_task_path": origin.task_path,
                "original_result_path": original_result_path,
                "execution_budget_ms": 900000 if (state["task_contract"].get("analysis_settings") or {}).get("mode") == "speed" else 1800000,
                "base_revision": original.revision,
                "current_revision": original.revision,
                "correction_records": correction_records,
                "correction_record_ids": [
                    record["record_id"] for record in correction_records
                ],
                "correction_input_id": "correction_records",
                "inputs": [
                    _input(
                        "correction_records",
                        correction_path,
                        "Comparison 选中的定向修正记录",
                    ),
                    *original_task.get("inputs", []),
                ],
                "result_path": str(closure_result_path),
            }
            _attach_test_tool_references(closure_task, run_directory(state))
            attach_test_capabilities(run_directory(state), closure_task)
            write_json(closure_task_path, closure_task)
            write_json(closure_result_path, copy_result_for_closure(
                original, SourceBinding(
                    data_root=str(Path(state["data_root"]).resolve()),
                    run_id=state["run_id"],
                    action_id=closure_action_id,
                    task_id=origin.task_id,
                ), closure_result_path,
            ).model_dump(mode="json"))
            add_action(progress, ActionState(
                action_id=closure_action_id,
                action="continue_agent",
                role="closure",
                stage="targeted_closure",
                task_path=str(closure_task_path),
                task_id=origin.task_id,
            ))
        progress.stage = "closing"
        save_progress(state, progress)
        return {**state, "ready_to_finalize": False, "lifecycle_status": progress.lifecycle_status, "stage": progress.stage, "agent_actions": [
            action.model_dump(mode="json") for action in progress.actions.values() if action.status == "pending"
        ]}
    if progress.stage == "closing":
        for action in current:
            if action.role == "closure":
                action.status = "accepted"
                progress.completed_closure_units.append(action.action_id.rsplit(":", 1)[-1])
                _task, result = _load_notes_action(state, action)
                progress.accepted_revisions[action.action_id] = result.revision
        progress.quality_status = "UNRESOLVED"
        progress.stage = "reporting"
        save_progress(state, progress)
        return {**state, "ready_to_finalize": True, "lifecycle_status": progress.lifecycle_status, "stage": progress.stage, "agent_actions": []}
    if progress.stage == "reporting":
        return {**state, "ready_to_finalize": True, "lifecycle_status": progress.lifecycle_status, "stage": progress.stage, "agent_actions": []}
    return {**state, "lifecycle_status": progress.lifecycle_status, "stage": progress.stage, "agent_actions": []}


def advance_source_first(state: PangeaState) -> PangeaState:
    progress = load_progress(state)
    if progress is None:
        raise ValueError("Run progress 不存在")
    if progress.lifecycle_status != "running":
        return {**state, "lifecycle_status": progress.lifecycle_status, "stage": progress.stage}
    return _source_first_advance(state, progress)


def _attach_test_tool_references(task: dict, run_dir: Path) -> None:
    manifest_path = run_dir / "inputs" / "source-manifest.json"
    manifest = read_json(manifest_path)
    references = [{"repo_id": item["repo_id"], "path": item["path"]}
                  for item in manifest.get("scope_expansion", {}).get("context_files", [])
                  if item.get("reason") == "test_tool_reference"]
    if references:
        task["test_tool_reference_paths"] = references
        known = {(item["repo_id"], item["path"]) for item in task.get("allowed_paths", [])}
        task.setdefault("allowed_paths", []).extend(item for item in references if (item["repo_id"], item["path"]) not in known)
