"""Client-facing source-first APIs.

These functions are intentionally thin wrappers around the frozen-source and
result stores.  The host supplies the exact task identity; this module never
searches another Run or guesses a replacement task.
"""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any
from uuid import uuid4

from pangea_agent.agent_io import read_json
from pangea_agent.contract_context import ContractContext
from pangea_agent.graph.result_store import (
    ResultStoreError,
    WARNING_PROJECTION_VERSION,
    active_records,
    current_result_warnings,
    append_records,
    compact_items_page,
    declare_completion,
    initialize_result,
    read_records,
    read_records_compact,
    read_result,
    repair_result_shell,
    supersession_map,
)
from pangea_agent.inventory.source_access import (
    compact_task_view,
    input_read as read_input,
    resolve_binding,
    expand_owned_files,
    planning_regions,
    source_index as read_source_index,
    source_read as read_source,
    source_search as search_source,
    task_open as open_task,
    prepare_task_source,
)
from pangea_agent.graph.workflow_store import (
    load_progress,
    save_progress,
    serialized_run_mutation,
    source_first_version_set_path,
)
from pangea_agent.models.source_first import ReviewDecision, SourceBinding
from pangea_agent.runtime_timing import runtime_timing
from pangea_agent.sequence_review import closure_sequence_feedback, sequence_closure


def _binding_and_result(
    data_root: str,
    run_id: str,
    action_id: str,
    task_id: str,
    *,
    writable: bool = False,
) -> tuple[SourceBinding, Path, dict[str, Any]]:
    binding, run_dir, action, task = resolve_binding(data_root, run_id, action_id, task_id)
    if writable:
        progress = load_progress({"data_root": data_root, "run_id": run_id})
        if progress is None or progress.lifecycle_status != "running" or progress.partial_delivery:
            raise ResultStoreError("Run 已停止或正在冻结交付，不能修改已保存结果")
    if writable and action.get("status") != "dispatched":
        raise ResultStoreError(
            f"Action 已提交或当前不可修改：status={action.get('status')!r}"
        )
    result_path = task.get("result_path")
    if not isinstance(result_path, str) or not result_path:
        raise ResultStoreError("当前 task 没有 Graph 创建的 result_path")
    path = Path(result_path).resolve()
    try:
        path.relative_to(run_dir)
    except ValueError as exc:
        raise ResultStoreError("result_path 越出当前 Run 数据边界") from exc
    if not path.is_file():
        raise ResultStoreError(f"Graph 创建的 result_path 不存在：{path}")
    return binding, path, task


def _effective_plan_units(result) -> list[dict[str, Any]]:
    units: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for record in active_records(result):
        if record.kind != "unit_plan" or not isinstance(record.body, dict):
            continue
        unit_id = record.body.get("unit_id")
        if not isinstance(unit_id, str) or not unit_id:
            continue
        if unit_id not in units:
            order.append(unit_id)
        units[unit_id] = record.body
    return [units[unit_id] for unit_id in order]


def _region_id(value: Any) -> str | None:
    if isinstance(value, str) and value:
        return value
    if isinstance(value, dict) and isinstance(value.get("region_id"), str):
        return value["region_id"]
    return None


def _plan_diagnostics(run_dir: Path, task: dict[str, Any], result, *, include_unassigned: bool = False) -> dict[str, Any]:
    from pangea_agent.inventory.on_demand import read_index
    index = read_index(run_dir)
    all_regions, required = planning_regions(index, task.get("owned_scope_paths", []))
    is_v2_risk_tracks = (task.get("record_contracts") or {}).get("blueprint") == "risk-blueprint-v1"
    owners: dict[str, list[str]] = {}
    track_owners: dict[tuple[str, str], list[str]] = {}
    unknown: list[dict[str, str]] = []
    units = _effective_plan_units(result)
    selection_issues = []
    for raw_unit in units:
        unit, issues = expand_owned_files(raw_unit, index, task.get("owned_scope_paths", []))
        unit_id = str(unit["unit_id"])
        raw_track = raw_unit.get("risk_track")
        track_bucket = (
            raw_track.strip()
            if is_v2_risk_tracks and isinstance(raw_track, str) and raw_track.strip()
            else ""
        )
        selection_issues.extend({"unit_id": unit_id, **issue} for issue in issues)
        if not unit.get("owned_regions"):
            selection_issues.append({"unit_id": unit_id, "field": "owned_regions", "reason": "owned_selection_required"})
        for key in ("owned_regions", "context_regions"):
            values = unit.get(key, [])
            for value in values if isinstance(values, list) else []:
                region_id = _region_id(value)
                if region_id is None or region_id not in all_regions:
                    unknown.append({"unit_id": unit_id, "field": key, "region_id": str(region_id)})
                elif key == "owned_regions":
                    owners.setdefault(region_id, []).append(unit_id)
                    track_owners.setdefault((track_bucket, region_id), []).append(unit_id)
    if is_v2_risk_tracks:
        duplicate = [
            {"region_id": region_id, **({"risk_track": track} if track else {}), "unit_ids": unit_ids}
            for (track, region_id), unit_ids in sorted(track_owners.items())
            if len(unit_ids) > 1
        ]
    else:
        duplicate = [
            {"region_id": region_id, "unit_ids": unit_ids}
            for region_id, unit_ids in sorted(owners.items())
            if len(unit_ids) > 1
        ]
    diagnostics = {
        "unit_count": len(units),
        "required_owned_region_count": len(required),
        "unknown_references": unknown,
        "selection_issues": selection_issues,
        "duplicate_owned_regions": duplicate,
        "unassigned_owned_regions": sorted(required - set(owners)),
        "scope_policy": task.get("scope_policy", "full-owned-v1"),
        "ready": bool(units) and not selection_issues and not unknown and not duplicate
        and (task.get("scope_policy") == "target-first-v1" or required <= set(owners)),
    }
    if (task.get("planning_io_policy") == "planning-io-v1"
            and task.get("scope_policy") == "target-first-v1" and not include_unassigned):
        unassigned = diagnostics.pop("unassigned_owned_regions")
        diagnostics["candidate_owned_region_count"] = diagnostics.pop("required_owned_region_count")
        diagnostics["unassigned_owned_region_count"] = len(unassigned)
        diagnostics["unassigned_candidates_query"] = {"command": "plan-candidates", "page_token": None}
        diagnostics["scope_note"] = "未分配项是冻结候选，不是待办或完成条件；是否属于目标由 Planning 判断。"
    if (task.get('record_contracts') or {}).get('check') == 'behavior-check-v1':
        from pangea_agent.risk_method_diagnostics import planning_diagnostics
        summary_path = run_dir / 'inputs/risk-signal-summary.json'
        diagnostics.update(planning_diagnostics(units, all_regions, read_json(summary_path) if summary_path.is_file() else {}))
    return diagnostics


def _review_routing_warnings(data_root: str, run_id: str, task: dict, result) -> list[dict]:
    """Current mechanical hints only; never choose findings or block completion."""
    if task.get("review_stage") != "comparison_review":
        return []
    from pangea_agent.graph.nodes.source_first import review_correction_routes

    progress = load_progress({"data_root": data_root, "run_id": run_id})
    known_units = {
        action.action_id.rsplit(":", 1)[-1]
        for action in progress.actions.values()
        if action.role == "analysis"
    } if progress else set()
    _disposition, _routes, messages = review_correction_routes(result, known_units)
    return [{"kind": "source_first_correction_routing", "message": message}
            for message in messages]


def _comparison_diagnostics(run_dir: Path, task: dict[str, Any], result) -> list[str]:
    records = active_records(result)
    decisions = [
        record for record in records
        if record.kind == "review_decision" and isinstance(record.body, dict)
    ]
    if not decisions:
        return ["comparison Reviewer 尚未提交 review_decision"]
    decision = decisions[-1].body
    version_set_id = task.get("version_set_id")
    errors: list[str] = []
    if decision.get("version_set_id") != version_set_id:
        errors.append("review_decision.version_set_id 与当前 comparison task 不一致")
    version_set = read_json(source_first_version_set_path({
        "data_root": str(run_dir.parents[1]),
        "run_id": run_dir.name,
    }))
    for entry in version_set.get("entries", []):
        path = entry.get("result_path")
        if not isinstance(path, str) or not Path(path).is_file():
            errors.append(f"comparison 审阅结果不存在：{entry.get('action_id')}")
            continue
        frozen = read_result(path)
        if frozen.revision != entry.get("revision"):
            errors.append(f"comparison 审阅版本已变化：{entry.get('action_id')}")
            continue
        if (decision.get("disposition") == "pass"
                and (task.get("record_contracts") or {}).get("sequence_review") == "sequence-path-review-v1"
                and entry.get("role") == "analysis"):
            from pangea_agent.sequence_review import missing_sequence_checks
            errors.extend(missing_sequence_checks(
                active_records(frozen), records, version_set_id, entry.get("unit_id")
            ))
    return errors


def validate_source_first_result(
    data_root: str,
    run_id: str,
    action_id: str,
    task_id: str,
) -> dict[str, Any]:
    """Validate only the consumability of a source-first result shell.

    A non-empty body is preserved for the Reviewer even when its prose is
    vague. Check identity, readable JSON, the completion declaration and the
    current stage's frozen delivery requirements without judging semantics.
    """

    binding, path, task = _binding_and_result(data_root, run_id, action_id, task_id)
    result = read_result(path)
    # ``read_records`` performs the binding check without exposing private
    # store internals; it also confirms the shell can be consumed as notes.
    view = read_records(path, binding, cursor=0, limit=1)
    records = active_records(result)
    warnings = list(view["current_warnings"])
    warnings.extend(_review_routing_warnings(data_root, run_id, task, result))
    if (task.get('record_contracts') or {}).get('check') == 'behavior-check-v1' and task.get('task_type') in {'source_first_analysis', 'source_first_closure'}:
        from pangea_agent.risk_method_diagnostics import analysis_unit_diagnostics
        signal_input = next((i for i in task.get('inputs', []) if i.get('input_id') == 'unit_risk_signals'), None)
        signals = read_json(Path(signal_input['path'])) if signal_input else {}
        warnings.append({'kind': 'risk_method_hint', **analysis_unit_diagnostics(task, records, signals)})
    if (task.get('record_contracts') or {}).get('check') == 'behavior-check-v2' and task.get('task_type') in {'source_first_analysis', 'source_first_closure'}:
        from pangea_agent.risk_v2_schema import blueprint_coverage_diagnostics
        bp_input = next((i for i in task.get('inputs', []) if i.get('input_id') == 'risk_blueprint'), None)
        dts_input = next((i for i in task.get('inputs', []) if i.get('input_id') == 'dts_context'), None)
        topo_input = next((i for i in task.get('inputs', []) if i.get('input_id') == 'track_topology'), None)
        bp_data = read_json(Path(bp_input['path'])) if bp_input and Path(bp_input['path']).is_file() else None
        dts_data = read_json(Path(dts_input['path'])) if dts_input and Path(dts_input['path']).is_file() else None
        topo_data = read_json(Path(topo_input['path'])) if topo_input and Path(topo_input['path']).is_file() else None
        v2_diag = blueprint_coverage_diagnostics(task.get('risk_track'), bp_data, records, dts_data, topo_data)
        if (
            v2_diag['missing_blueprint_entities']
            or v2_diag['unaddressed_homologous_dts']
            or v2_diag.get('uncovered_alloc_functions')
        ):
            warnings.append({'kind': 'risk_v2_coverage_hint', **v2_diag})
    if not records:
        return {
            "status": "incomplete",
            "reason": "result_path 没有当前有效 records，空结果不能作为完成交付",
            "revision": result.revision,
            "warnings": warnings,
        }
    if result.completion is None:
        return {
            "status": "incomplete",
            "reason": "正文已保存但 Agent 尚未提交 work_finish 完成声明",
            "revision": result.revision,
            "warnings": warnings,
        }
    if not result.completion.complete:
        return {
            "status": "incomplete",
            "reason": "Agent 明确声明当前结果未完成",
            "revision": result.revision,
            "warnings": warnings,
        }
    if result.completion.declared_revision != result.revision:
        return {
            "status": "invalid",
            "reason": (
                "completion.declared_revision 与当前 result revision 不一致："
                f"declared={result.completion.declared_revision} current={result.revision}"
            ),
            "revision": result.revision,
            "warnings": warnings,
        }
    if task.get("task_type") == "source_first_plan":
        diagnostics = _plan_diagnostics(path.parents[2], task, result)
        if not diagnostics["ready"]:
            return {
                "status": "incomplete",
                "reason": "Planning 需要原 Planner 局部更正：" + json.dumps(diagnostics, ensure_ascii=False),
                "revision": result.revision,
                "warnings": warnings,
                "diagnostics": diagnostics,
            }
    if task.get("review_stage") == "comparison_review":
        if (task.get('record_contracts') or {}).get('review_check') == 'behavior-review-check-v1':
            context = ContractContext(data_root, run_id, task, current_records=result.records)
            units, probes = context.review_sources()
            review_checks = [r.body for r in records if r.kind == 'note' and isinstance(r.body, dict) and r.body.get('format_version') == 'behavior-review-check-v1']
            def references(body, field, key):
                items = body.get(field, [])
                return [item[key] for item in items if isinstance(item, dict) and isinstance(item.get(key), str)] if isinstance(items, list) else []
            for unit_id, locked in units.items():
                reviews = [b for b in review_checks if b.get('unit_id') == unit_id]
                if not reviews:
                    warnings.append({'kind': 'review_check_missing', 'unit_id': unit_id, 'message': f'{unit_id} 缺少 behavior-review-check-v1 复核记录'})
                verdicts = {ref for b in reviews for ref in references(b, 'risk_verdicts', 'record_id')}
                for record in locked.values():
                    if record.kind == 'risk' and record.record_id not in verdicts:
                        warnings.append({'kind': 'review_verdict_missing', 'unit_id': unit_id, 'record_id': record.record_id})
            recalled = {(b['unit_id'], ref) for b in review_checks if isinstance(b.get('unit_id'), str) for ref in references(b, 'recall_items', 'probe_check_id')}
            for unit_id, check_id in sorted(context.required_probes - recalled):
                warnings.append({'kind': 'review_recall_missing', 'unit_id': unit_id, 'check_id': check_id})
        errors = _comparison_diagnostics(path.parents[2], task, result)
        if errors:
            return {
                "status": "incomplete",
                "reason": "Comparison 需要同一 Reviewer 更正：" + "; ".join(errors),
                "revision": result.revision,
                "warnings": warnings,
            }
    if task.get("task_type") == "source_first_closure":
        base_revision = task.get("base_revision")
        changed = any(
            record.created_revision > base_revision
            for record in result.records
        ) if isinstance(base_revision, int) else False
        if not changed:
            return {
                "status": "incomplete",
                "reason": "targeted closure 尚未写入本轮 correction record",
                "revision": result.revision,
                "warnings": warnings,
            }
        errors, feedback = closure_sequence_feedback(task, records, action_id)
        if errors:
            return {"status": "incomplete", "reason": "; ".join(errors),
                    "revision": result.revision, "warnings": warnings, "sequence_review": feedback}
    return {
        "status": "valid",
        "revision": result.revision,
        "record_count": len(records),
        "superseded_record_count": len(result.records) - len(records),
        "warnings": warnings,
    }


def task_open(data_root: str, run_id: str, action_id: str, task_id: str, *, prepare_source: bool = False) -> dict[str, Any]:
    opened = open_task(data_root, run_id, action_id, task_id)
    task = opened["task"]
    # All stages (including old frozen Runs) get a bounded view. Permissions
    # and preparation still resolve the original task, never this projection.
    opened["task"] = compact_task_view(task)
    if task.get("task_type") == "source_first_plan":
        binding, result_path, _ = _binding_and_result(data_root, run_id, action_id, task_id)
        opened["write_contract"] = {
            "revision": read_result(result_path).revision,
            "binding_args": ["--data-root", data_root, "--run-id", run_id, "--action-id", action_id, "--task-id", task_id],
            "unit_example": {"title": "目标功能", "purpose": "主责行为及必要依赖说明", "owned_files": [{"repo_id": "替换为真实仓库ID", "path": "替换为定位到的冻结路径"}], "context_files": []},
            "plan_write": ["plan-write", "<binding_args>", "--expected-revision", "<当前revision>", "--unit-file", "<当前worker scratch内的UTF-8 JSON文件>"],
            "finish": ["work-finish", "<binding_args>", "--revision", "<最后一次写入返回的revision>"],
            "note": "每次--unit-file只提交一个单元对象，根字段为title、purpose及归属，不包units数组或整份plan。owned_files为{repo_id,path}对象数组；context_files为字符串数组，使用仓库ID:冻结相对路径，无依赖用[]。新单元不填unit_id；更新使用返回的unit_id；逐次使用刚返回的revision。宿主负责settle，不必再次搜索schema。",
        }
        if (task.get('record_contracts') or {}).get('check') == 'behavior-check-v1':
            opened['write_contract']['unit_example']['risk_lenses'] = ['resource_lifecycle', 'boundary']
            opened['write_contract']['note'] += '申请与释放、生产与消费分在不同单元时，另一侧写入 context_files。'
        if (task.get('record_contracts') or {}).get('blueprint') == 'risk-blueprint-v1':
            opened['write_contract']['unit_example']['risk_track'] = 'memory_corruption'
            opened['write_contract']['note'] += (
                ' risk-method-v2 四轨派单需填写 risk_track（error_rollback / concurrency_timing / '
                'resource_lifecycle / memory_corruption）；不同 risk_track 的单元允许共享同一 owned_files。'
            )
        if task.get("planning_io_policy") == "planning-io-v1":
            from pangea_agent.inventory.planning_io import PLANNING_CAPABILITIES, planning_startup
            opened["planning_startup"] = planning_startup(data_root, run_id, action_id, task_id, task)
            opened["write_contract"]["capabilities"] = list(PLANNING_CAPABILITIES)
            opened["write_contract"]["plan_write_batch"] = [
                "plan-write-batch", "<binding_args>", "--expected-revision", "<当前revision>",
                "--units-file", "<scratch内单元对象数组文件>", "--request-id", "<本批稳定唯一ID>",
            ]
            opened["write_contract"]["note"] += (
                " 已确定的多个单元可用 plan-write-batch 一次原子保存，不等待全部规划；"
                "同一批重试使用相同 request-id 与载荷。复用此处 revision 或成功写入的 revision，"
                "replayed=true 时后续写入与 work-finish 使用 current_revision，"
                "只有冲突、状态不明或恢复时再 result-read。"
            )
    if task.get("task_type") == "source_first_analysis" and task.get("analysis_io_policy") == "analysis-io-v1":
        from pangea_agent.inventory.planning_io import ANALYSIS_CAPABILITIES, analysis_startup
        _, result_path, _ = _binding_and_result(data_root, run_id, action_id, task_id)
        opened["analysis_startup"] = analysis_startup(data_root, run_id, action_id, task_id, task)
        opened["write_contract"] = {
            "revision": read_result(result_path).revision,
            "binding_args": ["--data-root", data_root, "--run-id", run_id, "--action-id", action_id, "--task-id", task_id],
            "capabilities": list(ANALYSIS_CAPABILITIES),
            "result_write": ["result-write", "<binding_args>", "--expected-revision", "<当前revision>", "--records-file", "<当前worker scratch内的UTF-8 JSON文件>"],
            "result_supersede": ["result-supersede", "<binding_args>", "--expected-revision", "<当前revision>", "--target-record-ids-file", "<ID数组文件>", "--replacement-file", "<单条替换记录文件>"],
            "finish": ["work-finish", "<binding_args>", "--revision", "<最后一次写入返回的revision>"],
            "note": (
                "本任务提供 analysis_startup：直接消费其中 pages 原文，仅沿 pending_inputs 的 input_id/cursor 补读缺失页；"
                "多段独立源码或输入读取优先用 read-batch 合并为一次命令。"
                "复用此处 revision 或成功写入返回的 revision，只有冲突、状态不明或恢复时再 result-read。"
            ),
        }
    if not prepare_source:
        return opened
    if task.get("task_type") == "source_first_closure":
        _, path, _ = _binding_and_result(data_root, run_id, action_id, task_id)
        limit = min(60000, max(0, int(task.get("effective_context_budget", 0))) // 3)
        # Only explicit Reviewer addresses influence ordering; never extract IDs
        # from prose or infer which semantic records a finding should change.
        targets = set()
        for finding in task.get("correction_records", []):
            body = finding.get("body")
            refs = body.get("affected_records", []) if isinstance(body, dict) else []
            if isinstance(refs, list):
                targets.update(ref["record_id"] for ref in refs if isinstance(ref, dict)
                               and ref.get("unit_id") == task.get("unit_id")
                               and isinstance(ref.get("record_id"), str))
        records = active_records(read_result(path))
        records.sort(key=lambda record: record.record_id not in targets)
        material = {"original_records": [], "pending_original_record_ids": []}
        remaining = limit // 2
        for record in records:
            value = record.model_dump(mode="json")
            size = len(json.dumps(value, ensure_ascii=False))
            if size <= remaining:
                material["original_records"].append(value)
                remaining -= size
            else:
                material["pending_original_record_ids"].append(record.record_id)
        remaining = max(0, limit - len(json.dumps(material, ensure_ascii=False)))
        material.update(prepare_task_source(data_root, run_id, action_id, task_id, task, max_chars=remaining))
        opened["prepared_source"] = material
    else:
        opened["prepared_source"] = prepare_task_source(data_root, run_id, action_id, task_id, task)
    if task.get("task_type") == "source_first_analysis" and task.get("analysis_profile") in {"behavior-test-v1", "behavior-test-v2"}:
        pages = []
        pending = []
        remaining = 12_000
        for item in task.get("inputs", []):
            input_id = item["input_id"]
            if not input_id.startswith("example_"):
                continue
            if remaining <= 0:
                pending.append({"input_id": input_id, "cursor": None})
                continue
            page = read_input(data_root, run_id, action_id, task_id, input_id=input_id, max_chars=remaining)
            pages.append(page)
            remaining -= len(page["text"])
            if page["next_cursor"] is not None:
                pending.append({"input_id": input_id, "cursor": page["next_cursor"]})
        opened["prepared_examples"] = {"pages": pages, "pending_inputs": pending}
    return opened


def plan_candidates(data_root: str, run_id: str, action_id: str, task_id: str, *,
                    page_token: str | None = None, max_chars: int = 12_000) -> dict:
    """Optional candidate navigation, never a completeness obligation."""
    from hashlib import sha256

    binding, path, task = _binding_and_result(data_root, run_id, action_id, task_id)
    if task.get("task_type") != "source_first_plan":
        raise ResultStoreError("plan-candidates 只用于当前 planning task")
    result = read_result(path)
    diagnostics = _plan_diagnostics(path.parents[2], task, result, include_unassigned=True)
    candidates = diagnostics["unassigned_owned_regions"]
    # A source-index read can refine the on-demand region inventory without a
    # result revision. Bind cursors to this exact ordered list as well.
    candidates_sha256 = sha256(json.dumps(candidates, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
    return compact_items_page(
        metadata={"format_version": "pangea-plan-candidates-v1", "binding": binding.model_dump(mode="json"),
                  "revision": result.revision, "scope_policy": diagnostics["scope_policy"],
                  "candidate_count": len(candidates),
                  "usage": "候选导航不是待办；target-first 不要求全部分配。"},
        items=[{"item_type": "unassigned_candidate", "region_id": value} for value in candidates],
        token_context={"kind": "plan-candidates", **binding.model_dump(mode="json"), "revision": result.revision,
                       "candidates_sha256": candidates_sha256},
        page_token=page_token, max_chars=max_chars,
    )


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
    return read_input(
        data_root,
        run_id,
        action_id,
        task_id,
        input_id=input_id,
        cursor=cursor,
        max_chars=max_chars,
    )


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
    return read_source_index(
        data_root,
        run_id,
        action_id,
        task_id,
        repo_id=repo_id,
        path=path,
        cursor=cursor,
        page_size=page_size,
        view=view,
        page_token=page_token,
        max_chars=max_chars,
    )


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
    return read_source(
        data_root,
        run_id,
        action_id,
        task_id,
        repo_id=repo_id,
        path=path,
        region_id=region_id,
        line_start=line_start,
        line_end=line_end,
        cursor=cursor,
        max_lines=max_lines,
        view=view,
        page_token=page_token,
        max_chars=max_chars,
    )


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
    return search_source(
        data_root,
        run_id,
        action_id,
        task_id,
        query=query,
        repo_id=repo_id,
        path=path,
        cursor=cursor,
        page_size=page_size,
        view=view,
        page_token=page_token,
        max_chars=max_chars,
    )


@serialized_run_mutation
def result_write(
    data_root: str,
    run_id: str,
    action_id: str,
    task_id: str,
    *,
    expected_revision: int,
    records: list[dict[str, Any]],
    request_id: str | None = None,
) -> dict[str, Any]:
    if any(
        isinstance(record, dict) and record.get("kind") == "review_decision"
        for record in records
    ):
        raise ResultStoreError("review_decision 只能通过 review_decide 写入")
    binding, path, task = _binding_and_result(
        data_root, run_id, action_id, task_id, writable=True
    )
    if task.get("review_stage") == "comparison_review" and any(
        isinstance(record, dict) and record.get("kind") == "finding"
        for record in records
    ):
        raise ResultStoreError(
            "comparison finding 只能通过 comparison_finding_write 写入"
        )
    return append_records(
        path,
        binding,
        expected_revision,
        records,
        request_id=request_id,
        record_contracts=task.get("record_contracts"),
        context=ContractContext(data_root, run_id, task),
    )


@serialized_run_mutation
def comparison_finding_write(
    data_root: str,
    run_id: str,
    action_id: str,
    task_id: str,
    *,
    expected_revision: int,
    unit_ids: list[str],
    finding: dict[str, Any],
    replace_finding_record_ids: list[str] | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Append a comparison finding with an unambiguous unit route."""

    if (
        not isinstance(unit_ids, list)
        or not unit_ids
        or any(not isinstance(item, str) or not item for item in unit_ids)
    ):
        raise ResultStoreError("comparison_finding_write unit_ids 必须是非空 unit_id 数组")
    if len(set(unit_ids)) != len(unit_ids):
        raise ResultStoreError("comparison_finding_write unit_ids 不得重复")
    if not isinstance(finding, dict) or not isinstance(finding.get("summary"), str):
        raise ResultStoreError("comparison_finding_write finding.summary 必须是字符串")
    if not isinstance(finding.get("body"), str) or not finding["body"].strip():
        raise ResultStoreError("comparison_finding_write finding.body 必须是非空字符串")
    forbidden = {"kind", "relates_to", "supersedes"} & set(finding)
    if forbidden:
        raise ResultStoreError(
            "comparison_finding_write finding 不接受路由字段："
            f"{sorted(forbidden)}"
        )

    binding, path, task = _binding_and_result(
        data_root, run_id, action_id, task_id, writable=True
    )
    if task.get("review_stage") != "comparison_review":
        raise ResultStoreError("comparison_finding_write 只允许 comparison_review action")
    version_set_path = task.get("version_set_path")
    if not isinstance(version_set_path, str) or not version_set_path:
        version_set_path = str(source_first_version_set_path({
            "data_root": str(Path(data_root).resolve()),
            "run_id": run_id,
        }))
    version_set = read_json(Path(version_set_path))
    valid_unit_ids = {
        str(entry["unit_id"])
        for entry in version_set.get("entries", [])
        if isinstance(entry, dict) and isinstance(entry.get("unit_id"), str)
    }
    unknown = sorted(set(unit_ids) - valid_unit_ids)
    if unknown:
        raise ResultStoreError(
            "comparison_finding_write 只能引用 version set 中的 unit_id："
            f"未知={unknown}"
        )

    targets = replace_finding_record_ids or []
    if not isinstance(targets, list) or any(
        not isinstance(item, str) or not item for item in targets
    ):
        raise ResultStoreError("replace_finding_record_ids 必须是 record_id 数组")
    if len(set(targets)) != len(targets):
        raise ResultStoreError("replace_finding_record_ids 不得重复")
    current = read_result(path)
    active_by_id = {record.record_id: record for record in active_records(current)}
    invalid_targets = sorted(
        target for target in targets
        if target not in active_by_id or active_by_id[target].kind != "finding"
    )
    if invalid_targets:
        raise ResultStoreError(
            "replace_finding_record_ids 只能引用当前 active finding："
            f"不可用={invalid_targets}"
        )

    record: dict[str, Any] = {
        "kind": "finding",
        "body": finding,
        "relates_to": list(unit_ids),
        "supersedes": targets,
    }
    if isinstance(finding.get("evidence"), list):
        record["evidence"] = finding["evidence"]
    return append_records(
        path,
        binding,
        expected_revision,
        [record],
        request_id=request_id,
        record_contracts=task.get("record_contracts"),
        context=ContractContext(data_root, run_id, task),
    )


@serialized_run_mutation
def result_supersede(
    data_root: str,
    run_id: str,
    action_id: str,
    task_id: str,
    *,
    expected_revision: int,
    target_record_ids: list[str],
    replacement: dict[str, Any] | None = None,
    edits: list[dict[str, Any]] | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Append one replacement whose retirement links cannot be hidden in prose."""

    if (
        not isinstance(target_record_ids, list)
        or not target_record_ids
        or any(not isinstance(item, str) or not item for item in target_record_ids)
    ):
        raise ResultStoreError("result_supersede target_record_ids 必须是非空 record_id 数组")
    if len(set(target_record_ids)) != len(target_record_ids):
        raise ResultStoreError("result_supersede target_record_ids 不得重复")
    if edits is not None and replacement is not None:
        raise ResultStoreError("只选择 replacement 或 edits")
    if edits is None and (not isinstance(replacement, dict) or "body" not in replacement):
        raise ResultStoreError("result_supersede replacement 必须是包含 body 的 JSON object")
    if replacement is not None and replacement.get("kind") == "review_decision":
        raise ResultStoreError(
            "review_decision 只能通过 review_decide 的 replace_decision_record_ids 替换"
        )
    if replacement is not None and "supersedes" in replacement:
        raise ResultStoreError("replacement 不接受 supersedes；请只使用 target_record_ids")

    binding, path, task = _binding_and_result(
        data_root, run_id, action_id, task_id, writable=True
    )
    if (
        task.get("review_stage") == "comparison_review"
        and replacement is not None and replacement.get("kind") == "finding"
    ):
        raise ResultStoreError(
            "comparison finding 只能通过 comparison_finding_write 的 "
            "replace_finding_record_ids 替换"
        )
    current = read_result(path)
    if request_id and request_id in current.receipts:
        if current.receipts[request_id].get("request_fingerprint") is not None:
            raise ResultStoreError("request_id 已用于规划载荷，不能用于 result-supersede；请为替换记录使用新的 request_id")
        return dict(current.receipts[request_id])
    if edits is not None:
        if len(target_record_ids) != 1 or not isinstance(edits, list) or not edits:
            raise ResultStoreError("edits 需要一个目标记录及非空修改列表")
        target = next((r for r in active_records(current) if r.record_id == target_record_ids[0]), None)
        if target is None:
            raise ResultStoreError("edits 目标不是当前 active 记录")
        if target.kind in {"review_decision", "finding"}:
            raise ResultStoreError("该记录须使用专用审查提交入口")
        if current.revision != expected_revision:
            raise ResultStoreError(f"revision 已变化：expected={expected_revision}, actual={current.revision}")
        replacement = {"kind": target.kind, "body": edit_body(target.body, edits),
                       "evidence": target.evidence, "relates_to": target.relates_to}
    active = {record.record_id: record for record in active_records(current)}
    active_ids = set(active)
    unavailable = sorted(set(target_record_ids) - active_ids)
    if unavailable:
        raise ResultStoreError(
            "result_supersede 只能退休当前 active 的精确 record_id："
            f"不可用={unavailable}"
        )
    if "kind" not in replacement:
        kinds = {active[record_id].kind for record_id in target_record_ids}
        if len(kinds) != 1:
            raise ResultStoreError(
                "result_supersede 多目标类型不同；replacement 必须显式指定 kind："
                f"目标类型={sorted(kinds)}；原记录未退休"
            )
        replacement = {**replacement, "kind": kinds.pop()}
        if replacement["kind"] == "review_decision":
            raise ResultStoreError(
                "review_decision 只能通过 review_decide 的 replace_decision_record_ids 替换"
            )
        if replacement["kind"] == "finding" and task.get("review_stage") == "comparison_review":
            raise ResultStoreError(
                "comparison finding 只能通过 comparison_finding_write 的 "
                "replace_finding_record_ids 替换"
            )
    record = {**replacement, "supersedes": list(target_record_ids)}
    return append_records(
        path,
        binding,
        expected_revision,
        [record],
        request_id=request_id,
        record_contracts=task.get("record_contracts"),
        context=ContractContext(data_root, run_id, task),
    )


def edit_body(body: Any, edits: list[dict[str, Any]]) -> Any:
    """Apply Agent-authored exact text edits; preserve all other content."""
    updated = deepcopy(body)
    for index, edit in enumerate(edits):
        if not isinstance(edit, dict):
            raise ResultStoreError(f"edits[{index}] 必须是 object")
        path = edit.get("path", [])
        old, new = edit.get("old"), edit.get("new")
        if not isinstance(path, list) or not isinstance(old, str) or not old or not isinstance(new, str):
            raise ResultStoreError(f"edits[{index}] 需要 path 数组、非空 old 和字符串 new")
        if isinstance(updated, str) and path:
            raise ResultStoreError(
                f"edits[{index}] 当前 body 是字符串；使用 path=[]，old/new 填要替换的唯一文本片段，"
                "不要按 JSON 对象字段寻址或添加 body 前缀"
            )
        parent, value = None, updated
        for key in path:
            if not ((isinstance(value, dict) and isinstance(key, str) and key in value)
                    or (isinstance(value, list) and type(key) is int and 0 <= key < len(value))):
                raise ResultStoreError(f"edits[{index}].path 不存在：{path}")
            parent, value = value, value[key]
        count = value.count(old) if isinstance(value, str) else 0
        if count != 1:
            preview = value[:1600] if isinstance(value, str) else f"<非字符串字段: {type(value).__name__}>"
            remaining = max(0, len(value) - 1600) if isinstance(value, str) else 0
            raise ResultStoreError(
                f"edits[{index}] 原文必须唯一匹配：path={path}, matches={count}；"
                f"当前字段原文={preview!r}；未显示字符数={remaining}。"
                "本次修改未保存；核对当前记录后可用 kind/body 完整替换这一条，省略 edits。"
            )
        changed = value.replace(old, new, 1)
        if path:
            parent[path[-1]] = changed
        else:
            updated = changed
    return updated


@serialized_run_mutation
def result_repair(
    data_root: str,
    run_id: str,
    action_id: str,
    task_id: str,
    *,
    records: list[dict[str, Any]],
    expected_sha256: str,
) -> dict[str, Any]:
    binding, path, task = _binding_and_result(
        data_root, run_id, action_id, task_id, writable=True
    )
    return repair_result_shell(
        path,
        binding,
        records,
        expected_sha256=expected_sha256,
        record_contracts=task.get("record_contracts"),
        context=ContractContext(data_root, run_id, task),
    )


def result_read(
    data_root: str,
    run_id: str,
    action_id: str,
    task_id: str,
    *,
    record_id: str | None = None,
    cursor: int = 0,
    limit: int = 100,
    view: str = "legacy",
    page_token: str | None = None,
    max_chars: int = 12_000,
    include_history: bool = False,
) -> dict[str, Any]:
    binding, path, task = _binding_and_result(data_root, run_id, action_id, task_id)
    feedback = feedback_revision = None
    # Reserve space before compact paging. Never append unbudgeted metadata to a
    # full page, or repeat the diagnostic on every fragment of a large record.
    if sequence_closure(task) and (view == "legacy" or (
            view == "compact" and not page_token and isinstance(max_chars, int)
            and 4096 <= max_chars <= 24000)):
        snapshot = read_result(path)
        if snapshot.binding == binding:
            feedback_revision = snapshot.revision
            _, feedback = closure_sequence_feedback(task, active_records(snapshot), action_id, record_id)
        if feedback and view == "compact":
            reserve = len(json.dumps({"sequence_review": feedback}, ensure_ascii=False, separators=(",", ":")))
            if max_chars - reserve >= 1000:
                max_chars -= reserve
            else:
                feedback = None
    if view == "compact":
        response = read_records_compact(
            path,
            binding,
            record_id=record_id,
            include_history=include_history,
            page_token=page_token,
            max_chars=max_chars,
        )
    elif view != "legacy":
        raise ResultStoreError(f"未知 result_read view：{view}")
    else:
        response = read_records(
            path,
            binding,
            record_id=record_id,
            cursor=cursor,
            limit=limit,
        )
    if task.get("review_stage") == "comparison_review":
        response["routing_warnings"] = _review_routing_warnings(data_root, run_id, task, read_result(path))
    if feedback and feedback_revision == response["revision"]:
        response["sequence_review"] = feedback
    return response


def comparison_read(
    data_root: str,
    run_id: str,
    action_id: str,
    task_id: str,
    *,
    version_set_id: str,
    unit_id: str | None = None,
    cursor: int = 0,
    limit: int = 100,
    view: str = "legacy",
    page_token: str | None = None,
    max_chars: int = 12_000,
    include_history: bool = False,
) -> dict[str, Any]:
    """Read only the Graph-frozen versions exposed to comparison review.

    The caller supplies an opaque id from the comparison task.  It cannot
    provide arbitrary result paths or select a different Run/action.
    """

    comparison_binding, run_dir, _task_action, task = resolve_binding(
        data_root, run_id, action_id, task_id
    )
    if task.get("review_stage") != "comparison_review":
        raise ResultStoreError("comparison_read 仅允许 comparison_review task")
    if not isinstance(version_set_id, str) or not version_set_id:
        raise ResultStoreError("comparison_read 需要 version_set_id")
    if task.get("version_set_id") != version_set_id:
        raise ResultStoreError("version_set_id 与当前 comparison task 不一致")
    path = source_first_version_set_path(
        {"data_root": data_root, "run_id": run_id}
    ).resolve()
    try:
        path.relative_to(run_dir)
    except ValueError as exc:
        raise ResultStoreError("comparison version set 越出当前 Run 数据边界") from exc
    try:
        version_set = read_json(path)
    except (OSError, ValueError) as exc:
        raise ResultStoreError(f"comparison version set 不可读取：{path}") from exc
    if (
        not isinstance(version_set, dict)
        or version_set.get("format_version") != "pangea-version-set-v1"
        or version_set.get("version_set_id") != version_set_id
        or version_set.get("run_id") != run_id
    ):
        raise ResultStoreError("comparison version set 身份不一致")
    entries = version_set.get("entries")
    if not isinstance(entries, list):
        raise ResultStoreError("comparison version set 缺少 entries")
    if not isinstance(cursor, int) or cursor < 0:
        raise ResultStoreError("comparison_read cursor 无效")
    if not isinstance(limit, int) or limit < 1 or limit > 500:
        raise ResultStoreError("comparison_read limit 无效")

    selected = [
        item for item in entries
        if isinstance(item, dict)
        and (unit_id is None or item.get("unit_id") == unit_id)
    ]
    if view == "compact":
        items: list[dict[str, Any]] = []
        frozen_revisions: list[dict[str, Any]] = []
        total_record_count = 0
        active_record_count = 0
        warning_count = 0
        historical_warning_count = 0
        for entry in selected:
            entry_action_id = entry.get("action_id")
            entry_task_id = entry.get("task_id")
            result_path = entry.get("result_path")
            expected_revision = entry.get("revision")
            if not all(isinstance(value, str) and value for value in (entry_action_id, entry_task_id, result_path)):
                raise ResultStoreError("comparison version set 包含不完整 entry")
            candidate = Path(result_path).resolve()
            try:
                candidate.relative_to(run_dir)
            except ValueError as exc:
                raise ResultStoreError("comparison result_path 越出当前 Run 数据边界") from exc
            if not candidate.is_file():
                raise ResultStoreError(f"comparison result_path 不存在：{candidate}")
            result = read_result(candidate)
            if result.revision != expected_revision:
                raise ResultStoreError(
                    "comparison version set revision 已变化："
                    f"action={entry_action_id} expected={expected_revision} current={result.revision}"
                )
            superseded = supersession_map(result)
            records = result.records if include_history else active_records(result)
            for record in records:
                value = record.model_dump(mode="json")
                value["active"] = record.record_id not in superseded
                items.append({
                    "item_type": "record",
                    "role": entry.get("role"),
                    "unit_id": entry.get("unit_id"),
                    "action_id": entry_action_id,
                    "value": value,
                })
            if result.completion is not None:
                items.append({
                    "item_type": "completion",
                    "role": entry.get("role"),
                    "unit_id": entry.get("unit_id"),
                    "action_id": entry_action_id,
                    "value": result.completion.model_dump(mode="json"),
                })
            if include_history:
                items.extend({
                    "item_type": "warning",
                    "role": entry.get("role"),
                    "unit_id": entry.get("unit_id"),
                    "action_id": entry_action_id,
                    "value": warning,
                } for warning in result.warnings)
            else:
                items.extend({
                    "item_type": "warning", "role": entry.get("role"),
                    "unit_id": entry.get("unit_id"), "action_id": entry_action_id,
                    "value": warning,
                } for warning in current_result_warnings(result))
            total_record_count += len(result.records)
            active_record_count += len(active_records(result))
            warning_count += len(result.warnings if include_history else current_result_warnings(result))
            historical_warning_count += len(result.warnings)
            frozen_revisions.append({
                "action_id": entry_action_id,
                "revision": expected_revision,
            })
        return compact_items_page(
            metadata={
                "format_version": "pangea-comparison-read-compact-v1",
                "binding": comparison_binding.model_dump(mode="json"),
                "version_set_id": version_set_id,
                "total_record_count": total_record_count,
                "active_record_count": active_record_count,
                "warning_count": warning_count,
                "historical_warning_count": historical_warning_count,
                "include_history": bool(include_history),
            },
            items=items,
            token_context={
                "kind": "comparison",
                "warning_projection_version": WARNING_PROJECTION_VERSION,
                "run_id": run_id,
                "action_id": action_id,
                "task_id": task_id,
                "version_set_id": version_set_id,
                "unit_id": unit_id,
                "include_history": bool(include_history),
                "frozen_revisions": frozen_revisions,
            },
            page_token=page_token,
            max_chars=max_chars,
        )
    if view != "legacy":
        raise ResultStoreError(f"未知 comparison_read view：{view}")
    output: list[dict[str, Any]] = []
    for entry in selected:
        entry_action_id = entry.get("action_id")
        entry_task_id = entry.get("task_id")
        result_path = entry.get("result_path")
        expected_revision = entry.get("revision")
        if not all(isinstance(value, str) and value for value in (entry_action_id, entry_task_id, result_path)):
            raise ResultStoreError("comparison version set 包含不完整 entry")
        candidate = Path(result_path).resolve()
        try:
            candidate.relative_to(run_dir)
        except ValueError as exc:
            raise ResultStoreError("comparison result_path 越出当前 Run 数据边界") from exc
        if not candidate.is_file():
            raise ResultStoreError(f"comparison result_path 不存在：{candidate}")
        binding = SourceBinding(
            data_root=comparison_binding.data_root,
            run_id=run_id,
            action_id=entry_action_id,
            task_id=entry_task_id,
        )
        result = read_result(candidate)
        if result.revision != expected_revision:
            raise ResultStoreError(
                "comparison version set revision 已变化："
                f"action={entry_action_id} expected={expected_revision} current={result.revision}"
            )
        view = read_records(candidate, binding, cursor=cursor, limit=limit)
        output.append({
            "role": entry.get("role"),
            "unit_id": entry.get("unit_id"),
            "action_id": entry_action_id,
            "revision": view["revision"],
            "records": view["records"],
            "completion": view["completion"],
            "warnings": view["warnings"] if include_history else view["current_warnings"],
            "diagram_diagnostics": view["diagram_diagnostics"],
            "next_cursor": view["next_cursor"],
        })
    return {
        "format_version": "pangea-comparison-read-v1",
        "binding": comparison_binding.model_dump(mode="json"),
        "version_set_id": version_set_id,
        "entries": output,
    }


@serialized_run_mutation
def work_finish(
    data_root: str,
    run_id: str,
    action_id: str,
    task_id: str,
    *,
    revision: int,
    complete: bool = True,
    note: str = "",
    request_id: str | None = None,
) -> dict[str, Any]:
    identity = {"action_id": action_id, "task_id": task_id, "call_id": str(uuid4()),
                "request_id": request_id, "execution_id": None}
    with runtime_timing(data_root, run_id, identity, "work_finish", "total"):
        with runtime_timing(data_root, run_id, identity, "work_finish", "binding_and_result"):
            binding, path, task = _binding_and_result(data_root, run_id, action_id, task_id, writable=True)
        state = {"data_root": data_root, "run_id": run_id}
        with runtime_timing(data_root, run_id, identity, "work_finish", "progress_load"):
            progress = load_progress(state)
            if progress is not None:
                identity["execution_id"] = progress.actions[action_id].execution_id
        with runtime_timing(data_root, run_id, identity, "work_finish", "completion_write"):
            response = declare_completion(
                path,
                binding,
                revision,
                complete=complete,
                note=note,
                request_id=request_id,
            )
        if progress is not None:
            with runtime_timing(data_root, run_id, identity, "work_finish", "progress_save"):
                progress.first_finish_revisions.setdefault(action_id, int(response["revision"]))
                save_progress(state, progress)
        risk_check = (task.get('record_contracts') or {}).get('check') in {'behavior-check-v1', 'behavior-check-v2'}
        closure_check = sequence_closure(task)
        if risk_check or closure_check:
            validation = validate_source_first_result(data_root, run_id, action_id, task_id)
            # A receipt replay may refer to an older declaration. Do not present
            # the current revision's coordinates as a diagnosis of that receipt.
            if closure_check and response["revision"] != validation["revision"]:
                response.update(replayed=True, current_revision=validation["revision"])
            else:
                if risk_check:
                    response["warnings"] = validation.get("warnings", [])
                else:
                    validation.pop("warnings", None)
                if validation.get("sequence_review", {}).get("truncated"):
                    validation["reason"] = "缺少时序对照依据，按 sequence_review.missing 补齐后再用 result-read 核对剩余缺项"
                response.update(status=validation["status"], validation=validation)
        if task.get("review_stage") == "comparison_review":
            warnings = response.setdefault("warnings", [])
            warnings.extend(item for item in _review_routing_warnings(
                data_root, run_id, task, read_result(path)
            ) if item not in warnings)
        if (task.get("task_type") == "source_first_analysis"
                and (task.get("record_contracts") or {}).get("boundary_reconciliation") == "interface-boundary-reconciliation-v1"):
            advisories = _boundary_advisories(task, progress)
            response["boundary_advisories"] = advisories
            if advisories:
                warnings = response.setdefault("warnings", [])
                warnings.append({
                    "kind": "boundary_reconciliation_advisory",
                    "count": len(advisories),
                    "message": (
                        f"跨单元边界对账提示 {len(advisories)} 项（非阻断，供原单元按需核查前置条件或引用 ID；"
                        "其他并行单元尚未写完时可忽略缺失提示）。"
                    ),
                })
        return response


def _boundary_advisories(task: dict[str, Any], progress) -> list[dict[str, Any]]:
    """Non-blocking cross-unit boundary diagnostics for the finishing analysis unit."""
    if progress is None:
        return []
    current_unit = str(task.get("unit_id") or "")
    if not current_unit:
        return []
    from pangea_agent.boundary_reconciliation import reconcile_boundaries
    delivery: list[tuple[dict[str, Any], Any]] = []
    for action in progress.actions.values():
        if getattr(action, "role", None) != "analysis":
            continue
        task_path = getattr(action, "task_path", None)
        if not task_path:
            continue
        tp = Path(task_path)
        if not tp.is_file():
            continue
        try:
            action_task = read_json(tp)
            result_path = action_task.get("result_path")
            if not isinstance(result_path, str) or not result_path:
                continue
            rp = Path(result_path)
            if not rp.is_file():
                continue
            action_result = read_result(rp)
        except Exception:
            continue
        delivery.append(({"task": action_task}, action_result))
    if not delivery:
        return []
    reconciled = reconcile_boundaries(delivery)
    advisories: list[dict[str, Any]] = []
    for diag in reconciled.get("diagnostics", []):
        if diag.get("unit_id") == current_unit and diag.get("code") in {"reference_missing", "reference_ambiguous"}:
            advisories.append({"kind": "reference_diagnostic", **diag})
    for comp in reconciled.get("comparisons", []):
        if comp.get("status") != "declared_codes_differ":
            continue
        producer_unit = (comp.get("producer") or {}).get("unit_id")
        consumer_unit = (comp.get("consumer") or {}).get("unit_id")
        if current_unit in {producer_unit, consumer_unit}:
            advisories.append({
                "kind": "declared_codes_differ",
                "interface": list(comp.get("interface") or []),
                "producer_unit_id": producer_unit,
                "consumer_unit_id": consumer_unit,
                "differing_codes": comp.get("differing_codes", []),
            })
    return advisories


@serialized_run_mutation
def plan_write(
    data_root: str,
    run_id: str,
    action_id: str,
    task_id: str,
    *,
    expected_revision: int,
    unit: dict[str, Any],
    request_id: str | None = None,
) -> dict[str, Any]:
    """Save one Planning Agent unit as an ordinary source-first record.

    The body is preserved verbatim.  ``unit_id`` is returned as a deterministic
    machine handle for the Graph; no title, line count, or content heuristic is
    used to decide whether the proposed unit is semantically good.
    """

    from pangea_agent.cli.plan_batch import _write_plan_units
    response = _write_plan_units(data_root, run_id, action_id, task_id,
                                 expected_revision=expected_revision, units=[unit],
                                 request_id=request_id, mode="plan-write")
    saved = response["units"][0]
    return {**response, **saved}


@serialized_run_mutation
def review_decide(
    data_root: str,
    run_id: str,
    action_id: str,
    task_id: str,
    *,
    expected_revision: int,
    decision: dict[str, Any],
    replace_decision_record_ids: list[str] | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    if not isinstance(decision, dict):
        raise ResultStoreError("review_decide decision 必须是 JSON object")
    # Validate only the route vocabulary.  The conclusion and any additional
    # Reviewer fields remain in the original body and are not coerced into a
    # rich schema.
    if decision.get("disposition") not in {"pass", "unresolved", "finding"}:
        raise ResultStoreError(
            "review_decide disposition 必须是 pass、unresolved 或 finding"
        )
    binding, path, task = _binding_and_result(data_root, run_id, action_id, task_id, writable=True)
    targets = replace_decision_record_ids or []
    if not isinstance(targets, list) or any(
        not isinstance(item, str) or not item for item in targets
    ):
        raise ResultStoreError("replace_decision_record_ids 必须是 record_id 数组")
    if len(set(targets)) != len(targets):
        raise ResultStoreError("replace_decision_record_ids 不得重复")
    current = read_result(path)
    active_by_id = {record.record_id: record for record in active_records(current)}
    invalid_targets = sorted(
        target for target in targets
        if target not in active_by_id or active_by_id[target].kind != "review_decision"
    )
    if invalid_targets:
        raise ResultStoreError(
            "replace_decision_record_ids 只能引用当前 active review_decision："
            f"不可用={invalid_targets}"
        )
    if task.get("review_stage") == "comparison_review":
        expected_version_set = task.get("version_set_id")
        if (
            not isinstance(expected_version_set, str)
            or decision.get("version_set_id") != expected_version_set
        ):
            raise ResultStoreError(
                "comparison review_decide 必须回显 Graph 提供的 version_set_id"
            )
    response = append_records(
        path,
        binding,
        expected_revision,
        [{"kind": "review_decision", "body": decision, "supersedes": targets}],
        request_id=request_id,
        record_contracts=task.get("record_contracts"),
        context=ContractContext(data_root, run_id, task),
    )
    if task.get("review_stage") == "comparison_review":
        routing_warnings = _review_routing_warnings(data_root, run_id, task, read_result(path))
        response["warnings"].extend(routing_warnings)
        if routing_warnings:
            # Advisory feedback in the current tool call, not a new validator
            # gate or automatic continuation. Only the Reviewer may re-decide.
            response["routing_feedback"] = {
                "status": "warning",
                "saved": True,
                "action_id": action_id,
                "task_id": task_id,
                "result_path": str(path),
                "expected_revision": response["revision"],
                "replace_decision_record_ids": response["record_ids"],
                "message": (
                    "裁决及已有正文已保存。请同一 Reviewer 在 work-finish 前核对上述字段，"
                    "用 review_decide 和返回的 revision/replace_decision_record_ids "
                    "修正同一结果；选择修正对象或撤回由你决定。"
                    "此提示不阻断完成、不自动续接；未处理的路由不一致保留为 UNRESOLVED。"
                ),
            }
    return response


def initialize_notes_result(
    path: str | Path,
    *,
    data_root: str,
    run_id: str,
    action_id: str,
) -> None:
    """Helper used by Graph when a task has no host task id yet."""

    initialize_result(
        path,
        SourceBinding(
            data_root=str(Path(data_root).resolve()),
            run_id=run_id,
            action_id=action_id,
            task_id="pending",
        ),
    )


def parse_json_argument(value: str) -> Any:
    """Parse a CLI JSON argument without accepting a path fallback."""

    try:
        return json.loads(value)
    except json.JSONDecodeError as exc:
        raise ValueError(f"参数不是合法 JSON：{exc}") from exc
