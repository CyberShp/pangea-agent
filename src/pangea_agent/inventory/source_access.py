"""Read-only access to the frozen source view.

The worker receives this module through a client wrapper.  Every operation
resolves its run/action/task binding before opening a file and only accepts
paths present in the task's frozen source scope.  No repository discovery,
history lookup, or fallback to a live working tree is performed here.
"""

from __future__ import annotations

from pangea_agent.fs_paths import long_path, resolve_path

import base64
import json
import re
from pathlib import Path, PurePosixPath
from typing import Any
from . import repository_source

from pangea_agent.agent_io import read_json
from pangea_agent.graph.result_store import compact_items_page, compact_page_resume, source_text_page
from pangea_agent.graph.workflow_store import load_progress
from pangea_agent.inventory.source_regions import build_source_index
from pangea_agent.models.source_first import (
    SourceBinding,
    SourceFileIndex,
    SourceIndexFilePage,
    SourceIndexPage,
    SourceReadResult,
    SourceRegion,
    SourceRegionSummary,
    SourceSearchHit,
    SourceSearchResult,
)


class SourceAccessError(ValueError):
    """A deterministic binding or frozen-source boundary error."""


def planning_regions(index: dict, owned_paths: list[dict]) -> tuple[dict[str, dict], set[str]]:
    """The existing planning responsibility inventory, shared by both consumers."""
    regions = {
        str(region["region_id"]): region
        for file in index.get("files", []) if isinstance(file, dict)
        for region in file.get("regions", [])
        if isinstance(region, dict) and region.get("region_id")
    }
    paths = {(str(item.get("repo_id")), str(item.get("path")).replace("\\", "/"))
             for item in owned_paths if isinstance(item, dict) and item.get("repo_id") and item.get("path")}
    owned = {key: value for key, value in regions.items()
             if (str(value.get("repo_id")), str(value.get("path")).replace("\\", "/")) in paths}
    required = {key for key, value in owned.items() if value.get("kind") in {"function", "global"}}
    if not required:
        required = {key for key, value in owned.items() if value.get("kind") != "branch"}
    return regions, required


def expand_owned_files(unit: dict, index: dict, owned_paths: list[dict]) -> tuple[dict, list[dict]]:
    """Expand only the Planner's explicit frozen file selections; retain raw notes."""
    if "owned_files" not in unit or (unit.get("owned_files") == [] and unit.get("owned_regions")):
        return unit, []
    issues = []
    if unit.get("owned_regions"):
        issues.append({"field": "owned_files", "reason": "choose_owned_files_or_owned_regions"})
    choices = unit.get("owned_files")
    if not isinstance(choices, list) or not choices:
        return {**unit, "owned_regions": []}, [*issues, {"field": "owned_files", "reason": "nonempty_file_list_required"}]
    frozen = {(item.get("repo_id"), item.get("path")) for item in index.get("files", []) if isinstance(item, dict)}
    allowed = {(item["repo_id"], item["path"]) for item in owned_paths}
    regions, required = planning_regions(index, owned_paths)
    expanded = []
    for selection in choices:
        if not isinstance(selection, dict) or not all(isinstance(selection.get(key), str) for key in ("repo_id", "path")):
            issues.append({"field": "owned_files", "selection": selection, "reason": "repo_id_and_path_required"})
            continue
        path = selection["path"]
        # Boundary violations retain the same hard boundary as source reads.
        _normal_path(path)
        pair = (selection["repo_id"], path)
        if pair not in frozen or pair not in allowed:
            issues.append({"field": "owned_files", "selection": selection, "reason": "file_not_in_frozen_owned_scope"})
            continue
        if index.get("index_policy") == "on-demand-v1":
            base = next(f for f in index["files"] if (f["repo_id"], f["path"]) == pair)
            whole = [r["region_id"] for r in base["regions"] if r["kind"] == "raw" and r["line_start"] == 1 and r["line_end"] == base["line_count"]]
            expanded.extend(whole)
            continue
        expanded.extend(key for key, value in regions.items()
                        if key in required and (value.get("repo_id"), value.get("path")) == pair)
    return {**unit, "owned_regions": expanded}, issues


def _safe_identifier(value: str, label: str) -> str:
    if not isinstance(value, str) or not value or value in {".", ".."}:
        raise SourceAccessError(f"{label} 必须是非空标识")
    if any(char in value for char in "/\\"):
        raise SourceAccessError(f"{label} 不能包含路径分隔符")
    return value


def _run_state(data_root: str, run_id: str) -> dict[str, str]:
    return {
        "data_root": str(Path(data_root)),
        "run_id": _safe_identifier(run_id, "run_id"),
    }


def _run_dir(data_root: str, run_id: str) -> Path:
    root = resolve_path(Path(data_root))
    directory = resolve_path(root / "runs" / _safe_identifier(run_id, "run_id"))
    try:
        directory.relative_to(root / "runs")
    except ValueError as exc:
        raise SourceAccessError("Run 路径越过 data_root/runs 边界") from exc
    if not long_path(directory).is_dir():
        raise SourceAccessError(f"Run 不存在：{run_id}")
    return directory


def _task_payload(run_dir: Path, action_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    progress_payload = read_json(run_dir / "progress.json")
    actions = progress_payload.get("actions", {}) if isinstance(progress_payload, dict) else {}
    action = actions.get(action_id)
    if not isinstance(action, dict):
        raise SourceAccessError(f"Action 不存在：{action_id}")
    task_path = action.get("task_path")
    if not isinstance(task_path, str) or not task_path:
        raise SourceAccessError(f"Action 缺少 task_path：{action_id}")
    task_file = resolve_path(Path(task_path))
    try:
        task_file.relative_to(run_dir)
    except ValueError as exc:
        raise SourceAccessError("task_path 越出当前 Run 数据边界") from exc
    if not long_path(task_file).is_file():
        raise SourceAccessError(f"Action task 不存在：{task_file}")
    task = read_json(task_file)
    if not isinstance(task, dict):
        raise SourceAccessError("Action task 必须是 JSON object")
    return action, task


def resolve_binding(
    data_root: str,
    run_id: str,
    action_id: str,
    task_id: str,
) -> tuple[SourceBinding, Path, dict[str, Any], dict[str, Any]]:
    """Resolve and verify the exact binding supplied by the host."""

    run_id = _safe_identifier(run_id, "run_id")
    if not isinstance(action_id, str) or not action_id:
        raise SourceAccessError("action_id 不能为空")
    if not isinstance(task_id, str) or not task_id:
        raise SourceAccessError("task_id 不能为空")
    run_dir = _run_dir(data_root, run_id)
    action, task = _task_payload(run_dir, action_id)
    bound_task_id = action.get("task_id")
    if bound_task_id != task_id:
        raise SourceAccessError(
            "task_id 与 Graph 绑定不一致："
            f"expected={bound_task_id!r} actual={task_id!r}"
        )
    if action.get("status") not in {"dispatched", "settled", "accepted"}:
        raise SourceAccessError(
            f"Action 当前不可执行源码操作：status={action.get('status')!r}"
        )
    task_run_id = task.get("run_id")
    if task_run_id is not None and task_run_id != run_id:
        raise SourceAccessError("task.run_id 与当前 Run 不一致")
    task_action_id = task.get("action_id")
    if task_action_id is not None and task_action_id != action_id:
        raise SourceAccessError("task.action_id 与当前 Action 不一致")
    binding = SourceBinding(
        data_root=str(resolve_path(Path(data_root))),
        run_id=run_id,
        action_id=action_id,
        task_id=task_id,
    )
    return binding, run_dir, action, task


def compact_task_view(task: dict[str, Any]) -> dict[str, Any]:
    """Project a frozen task for context delivery, without changing its authority.

    Deferred fields remain available through bound, paginated input-read calls.
    This is a character-size decision only, never a selection of semantic relevance.
    """
    view, deferred = {}, {}
    remaining = 8000
    scopes = {"allowed_paths", "all_scope_paths", "owned_scope_paths", "reference_scope_paths"}
    identities = {"format_version", "task_type", "run_id", "action_id", "task_id", "unit_id",
                  "role", "stage", "review_stage", "review_mode", "version_set_id", "risk_track",
                  "result_path", "analysis_profile", "scenario", "execution_budget_ms", "record_contracts",
                  "planning_policy", "planning_io_policy", "scope_policy",
                  "source_investigation_policy", "source_investigation_instructions"}
    # Preserve small execution context before arbitrary metadata. Large values
    # still use the same bound paging contract, without semantic summarization.
    execution_context = ("analysis_settings", "target", "focus", "title", "purpose",
                         "primary_repository", "related_repositories",
                         "test_tool_reference_paths", "owned_regions", "context_regions",
                         "rubric_paths", "inputs")
    for key in sorted(task, key=lambda name: (0 if name in identities else
                                            1 + execution_context.index(name) if name in execution_context else 20)):
        value = task[key]
        size = len(json.dumps({key: value}, ensure_ascii=False))
        if key not in scopes and size <= min(2048, remaining):
            view[key] = value
            remaining -= size
        else:
            deferred[key] = {"input_id": f"task:{key}"}
            if isinstance(value, (list, dict)):
                deferred[key]["count"] = len(value)
    view["deferred_fields"] = deferred
    view["execution_context_navigation"] = (
        "先核对 analysis_settings、target/focus、title/purpose、owned_regions/context_regions、"
        "test_tool_reference_paths、rubric_paths/inputs；存在于 deferred_fields 时用其中 input_id "
        "经 input-read 分页读取。缺失字段不推造；大资料按需读，冻结规则沿 next_cursor 读完。"
    )
    if task.get("task_type") == "source_first_plan" and task.get("planning_io_policy") == "planning-io-v1":
        view["execution_context_navigation"] = (
            "先核对 target/focus、analysis_settings 与 planning_startup 已提供的冻结规划规则；"
            "仅补读 pending_inputs 或具体缺失字段，不把 inputs、工具参考或候选范围当逐项阅读清单。"
        )
    view["scope_navigation"] = "source-index/source-search 按需导航；deferred_fields 用 input-read --input-id ID 分页读取，不全量枚举依赖范围。"
    return view


def task_open(
    data_root: str,
    run_id: str,
    action_id: str,
    task_id: str,
    *,
    prepare_source: bool = False,
) -> dict[str, Any]:
    """Return the Graph-created task only after checking the real host binding."""

    binding, _, _, task = resolve_binding(data_root, run_id, action_id, task_id)
    opened = {
        "format_version": "pangea-task-open-v1",
        "binding": binding.model_dump(mode="json"),
        "task": task,
    }
    if prepare_source:
        opened["prepared_source"] = prepare_task_source(data_root, run_id, action_id, task_id, task)
    return opened


def prepare_task_source(data_root: str, run_id: str, action_id: str, task_id: str, task: dict, *, max_chars: int = 60000) -> dict:
    """Deliver literal, authorized source pages; the Agent decides their meaning."""
    requests = []
    warnings = []
    if task.get("task_type") == "source_first_analysis":
        requests = [{"repo_id": r["repo_id"], "path": r["path"],
                     **({"line_start": r["line_start"], "line_end": r["line_end"]}
                        if r.get("line_start") and r.get("line_end") else {})}
                    for r in task.get("owned_regions", []) if isinstance(r, dict)]
    elif task.get("review_stage") == "independent_review":
        requests = list(task.get("owned_scope_paths", []))
    elif task.get("task_type") == "source_first_closure":
        content, cursor = "", None
        while True:
            page = input_read(data_root, run_id, action_id, task_id,
                              input_id="correction_records", cursor=cursor, max_chars=24000)
            content += page["text"]
            cursor = page["next_cursor"]
            if not cursor:
                break
        for record in json.loads(content).get("records", []):
            for ref in record.get("evidence", []):
                address = None
                if isinstance(ref, str):
                    match = re.fullmatch(r"([^:]+):(.+):(\d+)(?:-(\d+))?", ref)
                    if match:
                        repo, path, start, end = match.groups()
                        address = dict(repo_id=repo, path=path, line_start=int(start), line_end=int(end or start))
                elif isinstance(ref, dict) and all(k in ref for k in ("repo_id", "path", "line_start", "line_end")):
                    address = {k: ref[k] for k in ("repo_id", "path", "line_start", "line_end")}
                if address is None:
                    warnings.append({"finding_record_id": record.get("record_id"), "reference": ref,
                                     "reason": "explicit_source_address_required"})
                else:
                    requests.append({**address, "finding_record_id": record.get("record_id")})
    # Bound the added prompt independently of potentially large task metadata.
    limit = min(max_chars, 60000, max(0, int(task.get("effective_context_budget", 0))) // 3)
    pages, pending, seen = [], [], set()
    used = 0
    for request in requests:
        key = json.dumps(request, sort_keys=True)
        if key in seen:
            continue
        seen.add(key)
        finding_id = request.get("finding_record_id")
        args = {k: v for k, v in request.items() if k != "finding_record_id"}
        while True:
            if limit - used < 1500:
                pending.append({"read": args, "finding_record_id": finding_id})
                break
            try:
                page = source_read(data_root, run_id, action_id, task_id,
                                   **args, view="text", max_chars=min(12000, limit - used - 300))
            except (SourceAccessError, ValueError) as exc:
                warnings.append({"read": args, "finding_record_id": finding_id, "reason": str(exc)})
                break
            delivered = {"source": page, "finding_record_id": finding_id}
            size = len(json.dumps(delivered, ensure_ascii=False))
            if used + size > limit:
                pending.append({"read": args, "finding_record_id": finding_id})
                break
            pages.append(delivered)
            used += size
            if not page["next_read"]:
                break
            args = page["next_read"]
            if task.get("task_type") == "source_first_closure":
                # Present one bounded page per citation before spending the
                # whole handoff on a large reference. The worker can continue.
                pending.append({"read": args, "finding_record_id": finding_id})
                break
    return {"pages": pages, "pending_reads": pending, "warnings": warnings,
            "source_delivery_complete": not pending and not warnings,
            "meaning": "Literal source delivery only; completeness does not establish semantic correctness."}


def input_read(
    data_root: str,
    run_id: str,
    action_id: str,
    task_id: str,
    *,
    input_id: str,
    cursor: str | None = None,
    max_chars: int = 12_000,
) -> dict[str, Any]:
    """Read a bounded page from one task-authorized frozen non-source input."""

    binding, run_dir, _, task = resolve_binding(data_root, run_id, action_id, task_id)
    if not isinstance(input_id, str) or not input_id:
        raise SourceAccessError("input_id 不能为空")
    if max_chars < 1 or max_chars > 24_000:
        raise SourceAccessError("max_chars 必须在 1 到 24000 之间")
    declared = {
        str(item.get("input_id")): item
        for item in task.get("inputs", [])
        if isinstance(item, dict) and item.get("input_id") and item.get("path")
    }
    item = declared.get(input_id)
    # Declared input IDs retain precedence for compatibility with old Runs.
    field = input_id.removeprefix("task:") if input_id.startswith("task:") else None
    if item is None and field in task:
        item = {"label": f"task.{field}"}
        content = json.dumps(task[field], ensure_ascii=False)
    elif item is None:
        raise SourceAccessError(f"input_id 不在当前 task scope：{input_id}")
    else:
        path = resolve_path(Path(str(item["path"])))
        try:
            path.relative_to(run_dir)
        except ValueError as exc:
            raise SourceAccessError("冻结输入路径越出当前 Run 数据边界") from exc
        if not long_path(path).is_file():
            raise SourceAccessError(f"冻结输入不存在：{input_id}")
        try:
            content = long_path(path).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise SourceAccessError(f"冻结输入不可读取：{input_id}") from exc
    offset = _decode_cursor(cursor)
    page = content[offset : offset + max_chars]
    next_cursor = _encode_cursor(offset + len(page)) if offset + len(page) < len(content) else None
    return {
        "format_version": "pangea-input-read-v1",
        "binding": binding.model_dump(mode="json"),
        "input_id": input_id,
        "label": item.get("label"),
        "text": page,
        "next_cursor": next_cursor,
        "total_chars": len(content),
    }


def _source_manifest(run_dir: Path, task: dict[str, Any]) -> dict[str, Any]:
    manifest_path = task.get("source_manifest_path")
    if not isinstance(manifest_path, str) or not manifest_path:
        candidate = run_dir / "inputs" / "source-manifest.json"
    else:
        candidate = resolve_path(Path(manifest_path))
        try:
            candidate.relative_to(run_dir)
        except ValueError as exc:
            raise SourceAccessError("source_manifest_path 越出当前 Run 数据边界") from exc
    if not long_path(candidate).is_file():
        raise SourceAccessError(f"冻结 source manifest 不存在：{candidate}")
    manifest = read_json(candidate)
    if not isinstance(manifest, dict):
        raise SourceAccessError("冻结 source manifest 必须是 JSON object")
    return manifest


def _normal_path(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SourceAccessError("源码路径不能为空")
    value = value.strip().replace("\\", "/")
    if value.startswith("/") or "\x00" in value:
        raise SourceAccessError(f"源码路径必须是安全的相对路径：{value!r}")
    parts = PurePosixPath(value).parts
    if ".." in parts:
        raise SourceAccessError(f"源码路径越过仓库边界：{value}")
    return str(PurePosixPath(value))


def _allowed_paths(task: dict[str, Any], manifest: dict[str, Any]) -> set[tuple[str, str]]:
    explicit = task.get("allowed_paths")
    result: set[tuple[str, str]] = set()
    if isinstance(explicit, list):
        for item in explicit:
            if isinstance(item, dict) and item.get("repo_id") and item.get("path"):
                result.add((str(item["repo_id"]), _normal_path(str(item["path"]))))
            elif isinstance(item, str) and ":" in item:
                repo_id, path = item.split(":", 1)
                result.add((repo_id, _normal_path(path)))
    if explicit is not None:
        return result
    source_scope = manifest.get("source_scope", [])
    context = manifest.get("scope_expansion", {}).get("context_files", [])
    repositories = manifest.get("repositories", [])
    repo_ids = [item.get("repo_id") for item in repositories if isinstance(item, dict)]
    for item in source_scope if isinstance(source_scope, list) else []:
        # source_scope in a manifest is path-only; use the unambiguous repo when
        # there is one.  Per-unit tasks always carry explicit allowed_paths.
        if len(repo_ids) == 1:
            result.add((str(repo_ids[0]), _normal_path(str(item))))
    if isinstance(context, list):
        for item in context:
            if isinstance(item, dict) and item.get("repo_id") and item.get("path"):
                result.add((str(item["repo_id"]), _normal_path(str(item["path"]))))
    for group in manifest.get("scope_expansion", {}).get("groups", []):
        if not isinstance(group, dict) or not group.get("repo_id"):
            continue
        repo_id = str(group["repo_id"])
        for key in ("code_paths", "context_paths"):
            for item in group.get(key, []) if isinstance(group.get(key, []), list) else []:
                result.add((repo_id, _normal_path(str(item))))
    return result


def _repositories(run_dir: Path, manifest: dict[str, Any]) -> dict[str, tuple[Path, dict[str, Any]]]:
    roots: dict[str, tuple[Path, dict[str, Any]]] = {}
    frozen_root = resolve_path(run_dir / "inputs" / "source")
    for item in manifest.get("repositories", []):
        if not isinstance(item, dict) or not item.get("repo_id") or not item.get("source_root"):
            continue
        repo_id = str(item["repo_id"])
        root = resolve_path(Path(str(item["source_root"])))
        try:
            root.relative_to(frozen_root)
        except ValueError as exc:
            raise SourceAccessError(
                f"冻结 repository source_root 越出 source 边界：{repo_id}:{root}"
            ) from exc
        roots[repo_id] = (root, item)
    if not roots:
        raise SourceAccessError("冻结 source manifest 没有可读 repository")
    return roots


def _inventory_index(run_dir: Path, task: dict[str, Any]) -> dict[str, Any]:
    index_path = run_dir / "inputs" / "source-index.json"
    if long_path(index_path).is_file():
        value = read_json(index_path)
        if isinstance(value, dict) and value.get("format_version") == "pangea-source-index-v1":
            from .on_demand import read_index
            return read_index(run_dir)
    inventory_path = task.get("inventory_path") or str(run_dir / "inputs" / "inventory.json")
    path = resolve_path(Path(str(inventory_path)))
    try:
        path.relative_to(run_dir)
    except ValueError as exc:
        raise SourceAccessError("inventory_path 越出当前 Run 数据边界") from exc
    return build_source_index(read_json(path))


def _decode_cursor(cursor: str | None) -> int:
    if not cursor:
        return 0
    try:
        value = base64.urlsafe_b64decode(cursor.encode("ascii") + b"===").decode("ascii")
        offset = int(value)
    except (ValueError, UnicodeError, base64.binascii.Error) as exc:
        raise SourceAccessError("无效的源码读取 cursor") from exc
    if offset < 0:
        raise SourceAccessError("源码读取 cursor 不能为负数")
    return offset


def _encode_cursor(offset: int) -> str:
    return base64.urlsafe_b64encode(str(offset).encode("ascii")).decode("ascii").rstrip("=")


def _file_allowed(repo_id: str, path: str, allowed: set[tuple[str, str]]) -> bool:
    return (repo_id, _normal_path(path)) in allowed


def _evidence_handle(run_id: str, repo_id: str, path: str, start: int, end: int) -> str:
    del run_id
    return f"{repo_id}:{_normal_path(path)}:{start}-{end}"


def source_index(
    data_root: str,
    run_id: str,
    action_id: str,
    task_id: str,
    *,
    repo_id: str | None = None,
    path: str | None = None,
    cursor: str | None = None,
    page_size: int = 50,
    view: str = "legacy",
    page_token: str | None = None,
    max_chars: int = 12_000,
) -> dict[str, Any]:
    binding, run_dir, _, task = resolve_binding(data_root, run_id, action_id, task_id)
    if view not in {"legacy", "compact"}:
        raise SourceAccessError(f"未知 source_index view：{view}")
    if page_size < 1 or page_size > 200:
        raise SourceAccessError("page_size 必须在 1 到 200 之间")
    if repository_source.enabled(task) and (repo_id is None or repo_id in repository_source.roots(run_dir, task)):
        return repository_source.list_index(binding, run_dir, task, repo_id, path,
                                            cursor, page_size, view, page_token, max_chars)
    manifest = _source_manifest(run_dir, task)
    allowed = _allowed_paths(task, manifest)
    index = _inventory_index(run_dir, task)
    if path and repo_id and index.get("index_policy") == "on-demand-v1" and (repo_id, _normal_path(path)) in allowed:
        normalized = _normal_path(path)
        if not _file_allowed(repo_id, normalized, allowed):
            raise SourceAccessError(f"源码文件不在当前 task scope：{repo_id}:{normalized}")
        repositories = _repositories(run_dir, manifest)
        _read_frozen_file(repositories, repo_id, normalized)
        from .on_demand import ensure_file_index
        ensure_file_index(run_dir, repo_id, normalized, repositories[repo_id][0])
        index = _inventory_index(run_dir, task)
    files = [
        SourceFileIndex.model_validate(item)
        for item in index.get("files", [])
        if isinstance(item, dict)
        and _file_allowed(str(item.get("repo_id", "")), str(item.get("path", "")), allowed)
    ]
    files.sort(key=lambda item: (item.repo_id, item.path))
    directory = None
    if path and repo_id:
        normalized = _normal_path(path)
        if not any(f.repo_id == repo_id and f.path == normalized for f in files):
            directory = normalized.rstrip("/")
            files = [f for f in files if f.repo_id == repo_id and f.path.startswith(directory + "/")]
            if not files:
                raise SourceAccessError("目录不在当前 task scope 或没有源码")
            path = None
    offset = _decode_cursor(cursor)
    owned = {
        (str(item.get("repo_id")), _normal_path(str(item.get("path"))))
        for item in task.get("owned_scope_paths", [])
        if isinstance(item, dict) and item.get("repo_id") and item.get("path")
    }
    if path is None:
        summaries = [
            SourceIndexFilePage(
                repo_id=item.repo_id,
                path=item.path,
                line_count=item.line_count,
                language=item.language,
                regions=[],
                region_count=len(item.regions),
                scope_role="owned" if (item.repo_id, item.path) in owned else "reference",
            )
            for item in files
            if repo_id is None or item.repo_id == repo_id
        ]
        if view == "compact":
            if cursor:
                raise SourceAccessError("compact source_index 使用 page_token，不接受 cursor")
            return compact_items_page(
                metadata={
                    "format_version": "pangea-source-index-compact-v1",
                    "binding": binding.model_dump(mode="json"),
                    "page_mode": "files",
                    "total_files": len(summaries),
                    "total_regions": sum(item.region_count for item in summaries),
                },
                items=[{"item_type": "file", "value": item.model_dump(mode="json")} for item in summaries],
                token_context={
                    "kind": "source-index",
                    "run_id": binding.run_id,
                    "action_id": binding.action_id,
                    "task_id": binding.task_id,
                    "repo_id": repo_id,
                    "path": directory,
                },
                page_token=page_token,
                max_chars=max_chars,
            )
        page = summaries[offset : offset + page_size]
        next_cursor = _encode_cursor(offset + page_size) if offset + page_size < len(summaries) else None
        return SourceIndexPage(
            binding=binding,
            files=page,
            next_cursor=next_cursor,
            total_files=len(summaries),
            total_regions=sum(item.region_count for item in summaries),
            page_mode="files",
        ).model_dump(mode="json")

    if not repo_id:
        raise SourceAccessError("按 path 读取 region 时必须同时提供 repo_id")
    normalized_path = _normal_path(path)
    selected = [item for item in files if item.repo_id == repo_id and item.path == normalized_path]
    if not selected:
        if _file_allowed(repo_id, normalized_path, allowed):
            raise SourceAccessError(f"当前文件没有 region 索引，但允许读取：{repo_id}:{normalized_path}；使用 source_read 或 source_search 读取冻结内容")
        raise SourceAccessError(f"源码文件不在当前 task scope：{repo_id}:{normalized_path}")
    source_file = selected[0]
    visible_regions = source_file.regions
    if task.get("task_type") == "source_first_plan":
        # Planning owns semantic work at function/file-declaration granularity.
        # Branch/type/raw regions remain available to analysis workers and to
        # literal search, but exposing hundreds of parser annotations here
        # encourages copying navigation coordinates into unit ownership.
        ownership_regions = [
            item for item in source_file.regions
            if item.kind != "branch"
            and (view == "compact" or item.kind in {"function", "global"})
        ]
        if not ownership_regions:
            ownership_regions = [item for item in source_file.regions if item.kind != "branch"]
        visible_regions = ownership_regions
    regions = [
        SourceRegionSummary(
            region_id=item.region_id,
            kind=item.kind,
            line_start=item.line_start,
            line_end=item.line_end,
            symbol=item.symbol,
        )
        for item in visible_regions[offset : offset + page_size]
    ]
    if view == "compact":
        if cursor:
            raise SourceAccessError("compact source_index 使用 page_token，不接受 cursor")
        all_regions = [
            SourceRegionSummary(
                region_id=item.region_id,
                kind=item.kind,
                line_start=item.line_start,
                line_end=item.line_end,
                symbol=item.symbol,
            )
            for item in visible_regions
        ]
        return compact_items_page(
            metadata={
                "format_version": "pangea-source-index-compact-v1",
                "binding": binding.model_dump(mode="json"),
                "page_mode": "regions",
                "repo_id": source_file.repo_id,
                "path": source_file.path,
                "line_count": source_file.line_count,
                "scope_role": "owned" if (source_file.repo_id, source_file.path) in owned else "reference",
                "total_files": 1,
                "total_regions": len(all_regions),
            },
            items=[{"item_type": "region", "value": item.model_dump(mode="json")} for item in all_regions],
            token_context={
                "kind": "source-index",
                "run_id": binding.run_id,
                "action_id": binding.action_id,
                "task_id": binding.task_id,
                "repo_id": repo_id,
                "path": normalized_path,
            },
            page_token=page_token,
            max_chars=max_chars,
        )
    next_cursor = _encode_cursor(offset + page_size) if offset + page_size < len(visible_regions) else None
    page = [SourceIndexFilePage(
        repo_id=source_file.repo_id,
        path=source_file.path,
        line_count=source_file.line_count,
        language=source_file.language,
        regions=regions,
        region_count=len(visible_regions),
        scope_role="owned" if (source_file.repo_id, source_file.path) in owned else "reference",
    )]
    return SourceIndexPage(
        binding=binding,
        files=page,
        next_cursor=next_cursor,
        total_files=1,
        total_regions=len(visible_regions),
        page_mode="regions",
    ).model_dump(mode="json")


def _read_frozen_file(
    repositories: dict[str, tuple[Path, dict[str, Any]]],
    repo_id: str,
    path: str,
) -> tuple[Path, list[str]]:
    path = _normal_path(path)
    repository = repositories.get(repo_id)
    if repository is None:
        raise SourceAccessError(f"未知冻结 repository：{repo_id}")
    root = repository[0]
    source = resolve_path(root / path)
    try:
        source.relative_to(root)
    except ValueError as exc:
        raise SourceAccessError(f"源码路径越过冻结 repository 边界：{repo_id}:{path}") from exc
    return source, _read_saved_lines(source, repo_id, path)


def _read_saved_lines(source: Path, repo_id: str, path: str) -> list[str]:
    if not long_path(source).is_file():
        raise SourceAccessError(f"冻结源码文件不存在：{repo_id}:{path}")
    try:
        lines = long_path(source).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        raise SourceAccessError(f"冻结源码不可读取：{source}") from exc
    return lines


def source_read(
    data_root: str,
    run_id: str,
    action_id: str,
    task_id: str,
    *,
    repo_id: str,
    path: str | None = None,
    region_id: str | None = None,
    line_start: int | None = None,
    line_end: int | None = None,
    cursor: str | None = None,
    max_lines: int = 400,
    view: str = "legacy",
    page_token: str | None = None,
    max_chars: int = 12_000,
) -> dict[str, Any]:
    binding, run_dir, _, task = resolve_binding(data_root, run_id, action_id, task_id)
    if view not in {"legacy", "compact", "text"}:
        raise SourceAccessError(f"未知 source_read view：{view}")
    if max_lines < 1 or max_lines > 2000:
        raise SourceAccessError("max_lines 必须在 1 到 2000 之间")
    resume = compact_page_resume(page_token) if view in {"compact", "text"} else {}
    manifest = _source_manifest(run_dir, task)
    allowed = _allowed_paths(task, manifest)
    index = _inventory_index(run_dir, task)
    candidate_region = None
    if repository_source.enabled(task):
        index = {**index, "files": [*index.get("files", []), *repository_source.supplemental_index(run_dir)]}
    if region_id:
        for item in index.get("files", []):
            for region in item.get("regions", []) if isinstance(item, dict) else []:
                if isinstance(region, dict) and region.get("region_id") == region_id:
                    candidate_region = region
                    break
            if candidate_region is not None:
                break
        if candidate_region is None:
            raise SourceAccessError(f"未知 source region：{region_id}")
        repo_id = str(candidate_region.get("repo_id"))
        path = str(candidate_region.get("path"))
        line_start = int(candidate_region.get("line_start", 1))
        line_end = int(candidate_region.get("line_end", line_start))
    if resume:
        # A continuation token is authoritative for the original source
        # range.  Callers only need to keep repo/path/region stable; repeating
        # or incrementing line bounds cannot accidentally invalidate a page.
        line_start = resume["line_start"]
        line_end = resume["line_end"]
    if not path:
        raise SourceAccessError("source_read 需要 path 或 region_id")
    path = _normal_path(path)
    # Planner can pass a saved related file as context. It still belongs to
    # the supplemental store and must go through its integrity check.
    if _file_allowed(repo_id, path, allowed) and (
        repo_id not in (task.get("related_repositories") or []) or (repo_id, path) in _allowed_paths({}, manifest)
    ):
        _, lines = _read_frozen_file(_repositories(run_dir, manifest), repo_id, path)
    elif repository_source.enabled(task):
        saved = repository_source.materialize(run_dir, task, repo_id, path, action_id)
        lines = _read_saved_lines(saved, repo_id, path)
    else:
        raise SourceAccessError(f"源码读取越出当前 task scope：{repo_id}:{path}")
    start = 1 if line_start is None else int(line_start)
    end = len(lines) if line_end is None else int(line_end)
    if start < 1 or end < start:
        raise SourceAccessError("source_read 行号范围无效")
    if start > len(lines) + 1:
        raise SourceAccessError("source_read 起始行超出文件范围")
    end = min(end, len(lines))
    requested_start = start
    if view == "text":
        if cursor:
            raise SourceAccessError("text source_read 使用 page_token，不接受 cursor")
        return source_text_page(
            metadata={"format_version": "pangea-source-read-text-v1",
                      "binding": binding.model_dump(mode="json"), "repo_id": repo_id, "path": path},
            lines=lines[start - 1:end],
            token_context={"kind": "source-read-text", "run_id": binding.run_id,
                           "action_id": binding.action_id, "task_id": binding.task_id,
                           "repo_id": repo_id, "path": path, "region_id": region_id,
                           "line_start": start, "line_end": end},
            page_token=page_token, max_chars=max_chars,
        )
    if view == "compact":
        if cursor:
            raise SourceAccessError("compact source_read 使用 page_token，不接受 cursor")
        line_items = [
            {"item_type": "source_line", "line": number, "text": lines[number - 1]}
            for number in range(start, end + 1)
        ]
        return compact_items_page(
            metadata={
                "format_version": "pangea-source-read-compact-v1",
                "binding": binding.model_dump(mode="json"),
                "repo_id": repo_id,
                "path": path,
                "line_start": start,
                "line_end": end,
                "evidence_handle": _evidence_handle(binding.run_id, repo_id, path, start, end),
            },
            items=line_items,
            token_context={
                "kind": "source-read",
                "run_id": binding.run_id,
                "action_id": binding.action_id,
                "task_id": binding.task_id,
                "repo_id": repo_id,
                "path": path,
                "region_id": region_id,
                "line_start": start,
                "line_end": end,
            },
            page_token=page_token,
            max_chars=max_chars,
        )
    offset = _decode_cursor(cursor)
    start += offset
    if start > end:
        raise SourceAccessError("source_read cursor 已超出指定范围")
    page_end = min(end, start + max_lines - 1)
    text = "\n".join(
        f"{number}: {lines[number - 1]}"
        for number in range(start, page_end + 1)
    )
    next_cursor = (
        _encode_cursor(page_end - requested_start + 1)
        if page_end < end
        else None
    )
    return SourceReadResult(
        binding=binding,
        repo_id=repo_id,
        path=path,
        line_start=start,
        line_end=page_end,
        text=text,
        evidence_handle=_evidence_handle(binding.run_id, repo_id, path, start, page_end),
        next_cursor=next_cursor,
    ).model_dump(mode="json")


def source_search(
    data_root: str,
    run_id: str,
    action_id: str,
    task_id: str,
    *,
    query: str,
    repo_id: str | None = None,
    path: str | None = None,
    cursor: str | None = None,
    page_size: int = 100,
    view: str = "legacy",
    page_token: str | None = None,
    max_chars: int = 12_000,
) -> dict[str, Any]:
    binding, run_dir, _, task = resolve_binding(data_root, run_id, action_id, task_id)
    if view not in {"legacy", "compact"}:
        raise SourceAccessError(f"未知 source_search view：{view}")
    if not isinstance(query, str) or not query:
        raise SourceAccessError("source_search query 不能为空")
    if page_size < 1 or page_size > 500:
        raise SourceAccessError("page_size 必须在 1 到 500 之间")
    if repository_source.enabled(task) and (repo_id is None or repo_id in repository_source.roots(run_dir, task)):
        return repository_source.search(binding, run_dir, task, query, repo_id, path,
                                        cursor, page_size, view, page_token, max_chars)
    manifest = _source_manifest(run_dir, task)
    allowed = _allowed_paths(task, manifest)
    if repo_id and repo_id not in {item[0] for item in allowed}:
        raise SourceAccessError(f"source_search repository 不在 task scope：{repo_id}")
    normalized_path = _normal_path(path) if path else None
    repositories = _repositories(run_dir, manifest)
    index = _inventory_index(run_dir, task)
    regions_by_file = {
        (str(item.get("repo_id")), _normal_path(str(item.get("path")))): [
            SourceRegion.model_validate(region)
            for region in item.get("regions", [])
            if isinstance(region, dict)
        ]
        for item in index.get("files", [])
        if isinstance(item, dict)
        and item.get("repo_id")
        and item.get("path")
        and _file_allowed(str(item["repo_id"]), str(item["path"]), allowed)
    }
    hits: list[SourceSearchHit] = []
    for current_repo, current_path in sorted(allowed):
        if repo_id and current_repo != repo_id:
            continue
        if (normalized_path and current_path != normalized_path
                and not current_path.startswith(normalized_path.rstrip("/") + "/")):
            continue
        _, lines = _read_frozen_file(repositories, current_repo, current_path)
        for line_number, line in enumerate(lines, 1):
            if query not in line:
                continue
            hits.append(SourceSearchHit(
                repo_id=current_repo,
                path=current_path,
                line=line_number,
                text=line,
                evidence_handle=_evidence_handle(
                    binding.run_id, current_repo, current_path, line_number, line_number
                ),
                region_ids=[
                    region.region_id
                    for region in regions_by_file.get((current_repo, current_path), [])
                    if region.line_start <= line_number <= region.line_end
                ],
            ))
    if view == "compact":
        if cursor:
            raise SourceAccessError("compact source_search 使用 page_token，不接受 cursor")
        preview_hits = []
        for hit in hits:
            value = hit.model_dump(mode="json")
            text = value.get("text", "")
            value["text"] = text if len(text) <= 240 else text[:240]
            value["text_truncated"] = len(text) > 240
            value.pop("region_ids", None)
            preview_hits.append({"item_type": "hit", "value": value})
        return compact_items_page(
            metadata={
                "format_version": "pangea-source-search-compact-v1",
                "binding": binding.model_dump(mode="json"),
                "query": query,
                "total_hits": len(preview_hits),
            },
            items=preview_hits,
            token_context={
                "kind": "source-search",
                "run_id": binding.run_id,
                "action_id": binding.action_id,
                "task_id": binding.task_id,
                "query": query,
                "repo_id": repo_id,
                "path": normalized_path,
            },
            page_token=page_token,
            max_chars=max_chars,
        )
    offset = _decode_cursor(cursor)
    page = hits[offset : offset + page_size]
    next_cursor = _encode_cursor(offset + page_size) if offset + page_size < len(hits) else None
    return SourceSearchResult(
        binding=binding,
        query=query,
        hits=page,
        next_cursor=next_cursor,
    ).model_dump(mode="json")
