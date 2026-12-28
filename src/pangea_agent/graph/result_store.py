"""Atomic, append-oriented storage for source-first Agent notes.

This store owns the envelope and revision.  It never interprets the prose in
``record.body``.  A malformed request or a stale revision is reported to the
caller; a valid but unknown ``kind`` or relation is preserved with a warning so
the rest of a Run remains readable.
"""

from __future__ import annotations

import base64
import json
import hashlib
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from pangea_agent.agent_io import read_json, write_json
from pangea_agent.flow_schema import check_flow_structure, flow_stability_warnings, format_flow_errors
from pangea_agent.diagram_contract import DIAGRAM_CONTRACT, FLOW_ONLY_CONTRACT, diagram_diagnostics
from pangea_agent.risk_schema import RISK_FORMAT, RISK_FORMAT_V2, check_risk_structure, format_risk_errors
from pangea_agent.test_case_schema import TEST_CASE_FORMAT, check_test_case_structure, format_test_case_errors
from pangea_agent.contract_context import ContractContext
from pangea_agent.coverage_diagnostics import COVERAGE_REFERENCE_CONTRACT, coverage_reference_diagnostics
from pangea_agent.check_schema import CHECK_FORMAT, check_check_structure
from pangea_agent.review_check_schema import REVIEW_CHECK_FORMAT, check_review_check_structure, check_review_references
from pangea_agent.evidence_quotes import check_quotes
from pangea_agent.models.source_first import (
    CompletionDeclaration,
    NoteRecord,
    NotesResult,
    SourceBinding,
)


# Bump when compact warning selection/order changes independently of revision.
WARNING_PROJECTION_VERSION = "result-warnings-v1"


class ResultStoreError(ValueError):
    """A deterministic result-store contract error."""


def _check_test_case_records(records: list, record_contracts: dict[str, str] | None) -> None:
    """Collect the batch's case-format errors without mutating prior results."""
    if (record_contracts or {}).get("test_case") != TEST_CASE_FORMAT:
        return
    errors = [
        (offset, error)
        for offset, item in enumerate(records)
        if isinstance(item, dict) and item.get("kind") == "test_case"
        for error in check_test_case_structure(item.get("body"))
    ]
    if errors:
        raise ResultStoreError(format_test_case_errors(errors))


def _check_record_contract(offset, kind, body, record_contracts, context=None):
    from pangea_agent.readiness_diagnostics import READINESS_CONTRACT, readiness_diagnostics
    from pangea_agent.source_fact_diagnostics import SOURCE_FACT_CONTRACT, source_fact_diagnostics, DeferredSourceResolver
    from pangea_agent.risk_falsifier import FALSIFIER_CONTRACT, falsifier_diagnostics
    warnings = _check_existing_record_contract(offset, kind, body, record_contracts, context)
    contracts = record_contracts or {}
    if kind == "test_case" and contracts.get("readiness") == READINESS_CONTRACT:
        warnings.extend({"record_index": offset, **item} for item in readiness_diagnostics(body))
    if kind in {"risk", "test_case", "flow"} and contracts.get("source_facts") == SOURCE_FACT_CONTRACT:
        if context is None:
            warnings.append({"record_index": offset, "kind": "source_fact_hint", "code": "context_unavailable",
                             "field": "body.source_evidence", "message": "冻结源码上下文不可用，核对未完成；原文保留。"})
        else:
            warnings.extend({"record_index": offset, **item} for item in source_fact_diagnostics(body, DeferredSourceResolver(context)))
    if kind == "risk" and contracts.get("risk_falsifier") == FALSIFIER_CONTRACT:
        resolver = DeferredSourceResolver(context) if context is not None else None
        warnings.extend({"record_index": offset, **item} for item in falsifier_diagnostics(body, resolver))
    return warnings


def _check_existing_record_contract(
    offset: int, kind: Any, body: Any, record_contracts: dict[str, str] | None,
    context: ContractContext | None = None,
) -> list[dict]:
    """按任务冻结格式检查本次写入；未声明的旧任务沿用其原格式。"""
    if (record_contracts or {}).get("coverage_reference") == COVERAGE_REFERENCE_CONTRACT and kind in {"unit_plan", "test_case", "test_case_group"}:
        if context is None:
            return [{"kind": "coverage_reference_hint", "record_index": offset,
                     "code": "coverage_context_unavailable", "message": "缺少冻结 Coverage 上下文，引用待核对；原文保留。"}]
        try:
            gaps = read_json(context.run_dir / "inputs" / "coverage-gaps.json")
        except (OSError, ValueError):
            gaps = None  # Unavailable evidence is not an empty set of gaps.
        return [{"record_index": offset, **item} for item in coverage_reference_diagnostics(
            kind, body, gaps)]
    if kind == "flow":
        errors = check_flow_structure(body)
        if errors:
            raise ResultStoreError(format_flow_errors(offset, errors))
        # Existing stable-v1 diagnostics must reach the original worker in the
        # write response, before it finishes. These are advisory only: preserve
        # the body and allow the worker to supersede its own record in this turn.
        warnings = [{"kind": "flow_path_hint", "record_index": offset, "message": message}
                    for message in flow_stability_warnings(body)]
        # Only tasks that froze this contract receive new diagnostics. Historical
        # records remain readable under their original rubric without new gates.
        diagram_contract = (record_contracts or {}).get("diagram")
        if diagram_contract in (FLOW_ONLY_CONTRACT, DIAGRAM_CONTRACT):
            warnings.extend({"record_index": offset, **item}
                            for item in diagram_diagnostics(body, strict=True, contract=diagram_contract))
        return warnings
    elif kind == "risk" and (record_contracts or {}).get("risk") == RISK_FORMAT:
        errors = check_risk_structure(body)
        if errors:
            raise ResultStoreError(format_risk_errors(offset, errors))
    contracts = record_contracts or {}
    # risk-method-v2 advisory hints (preserve worker records on write; emit deterministic warnings).
    if (
        kind == "note"
        and contracts.get("blueprint") == "risk-blueprint-v1"
        and isinstance(body, dict)
        and body.get("format_version") == "risk-blueprint-v1"
    ):
        from pangea_agent.risk_v2_schema import check_blueprint_structure
        return [
            {"kind": "blueprint_contract_hint", "record_index": offset, "message": err}
            for err in check_blueprint_structure(body)
        ]
    if kind == "check" and contracts.get("check") == "behavior-check-v2":
        from pangea_agent.risk_v2_schema import check_check_v2_structure
        v2_warnings = [
            {"kind": "check_contract_hint", "record_index": offset, "message": err}
            for err in check_check_v2_structure(body)
        ]
        if isinstance(body, dict) and body.get("conclusion") in ("confirmed", "needs_runtime_verification", "excluded") and context is not None:
            v2_warnings.extend(
                {"kind": "evidence_quote_mismatch", "record_index": offset, "message": err}
                for err in check_quotes(body.get("evidence_quotes"), context.resolver)
            )
        return v2_warnings
    if kind == "risk" and contracts.get("risk") == "behavior-risk-v3":
        from pangea_agent.risk_v2_schema import check_risk_v3_structure
        v3_warnings = [
            {"kind": "risk_contract_hint", "record_index": offset, "message": err}
            for err in check_risk_v3_structure(body)
        ]
        if isinstance(body, dict) and context is not None:
            v3_warnings.extend(
                {"kind": "evidence_quote_mismatch", "record_index": offset, "message": err}
                for err in check_quotes(
                    body.get("evidence_quotes"),
                    context.resolver,
                    required_refs=body.get("source_evidence", []),
                )
            )
        return v3_warnings
    new_contract = (kind == 'risk' and contracts.get('risk') == RISK_FORMAT_V2
                    or kind == 'check' and contracts.get('check') == CHECK_FORMAT
                    or kind == 'note' and contracts.get('review_check') == REVIEW_CHECK_FORMAT
                    and isinstance(body, dict) and body.get('format_version') == REVIEW_CHECK_FORMAT
                    or kind == 'finding' and contracts.get('review_check') == REVIEW_CHECK_FORMAT)
    new_contract = new_contract or kind == 'unit_plan' and contracts.get('check') == CHECK_FORMAT
    if not new_contract:
        return []
    if context is None:
        raise ResultStoreError('内部错误：缺少冻结源码上下文')
    warnings = []
    def warn(code, errors):
        warnings.extend({'kind': code, 'record_index': offset, 'message': error} for error in errors)
    if kind == 'risk':
        warn('risk_contract_hint', check_risk_structure(body, RISK_FORMAT_V2))
    elif kind == 'unit_plan' and isinstance(body, dict):
        for field in ('methodology_ids', 'risk_lenses'):
            value = body.get(field, [])
            if not isinstance(value, list) or any(not isinstance(s, str) or not s for s in value):
                warn('planning_contract_hint', [f'{field} 必须是字符串数组'])
    elif kind == 'check':
        warn('check_contract_hint', check_check_structure(body))
        if isinstance(body, dict):
            ids = body.get('signal_ids', [])
            if isinstance(ids, list):
                warn('check_contract_hint', [f'未知 signal_id：{s}' for s in ids if not isinstance(s, str) or s not in context.signal_ids])
            if context.task.get('task_type') == 'source_first_review':
                unit_id = body.get('unit_id')
                if not isinstance(unit_id, str) or unit_id not in context.unit_ids:
                    warn('check_contract_hint', ['review check.unit_id 必须是计划中的真实单元'])
    elif kind == 'note':
        errors = check_review_check_structure(body)
        warn('review_check_contract_hint', errors)
        if not errors:
            warn('review_check_reference_hint', check_review_references(body, context))
        for field in ('risk_verdicts', 'recall_items', 'ledger_spot_checks'):
            items = body.get(field, [])
            for item in items if isinstance(items, list) else []:
                if isinstance(item, dict) and 'evidence_quotes' in item:
                    warn('evidence_quote_mismatch', check_quotes(item['evidence_quotes'], context.resolver))
    elif kind == 'finding' and isinstance(body, dict) and 'affected_records' in body:
        units = {}
        if context.task.get('review_stage') == 'comparison_review':
            units, _ = context.review_sources()
        else:
            warn('review_check_reference_hint', ['affected_records 只在 comparison_review 中核对'])
        refs = body['affected_records']
        if not isinstance(refs, list):
            warn('review_check_reference_hint', ['affected_records 必须是对象数组'])
        else:
            for ref in refs:
                if (not isinstance(ref, dict) or not isinstance(ref.get('unit_id'), str)
                        or not isinstance(ref.get('record_id'), str)
                        or ref['record_id'] not in units.get(ref['unit_id'], {})
                        or not isinstance(context.incoming_relates_to, list)
                        or ref['unit_id'] not in context.incoming_relates_to):
                    warn('review_check_reference_hint', [f'affected_records 引用不存在：{ref}'])
    if isinstance(body, dict) and (kind == 'risk' or 'evidence_quotes' in body):
        warn('evidence_quote_mismatch', check_quotes(body.get('evidence_quotes'), context.resolver,
             required_refs=body.get('source_evidence', []) if kind == 'risk' else None))
    return warnings


class RevisionConflict(ResultStoreError):
    def __init__(self, path: Path, expected: int, current: int) -> None:
        self.path = path
        self.expected_revision = expected
        self.current_revision = current
        super().__init__(
            f"result revision conflict: expected={expected} current={current} path={path}"
        )


class ResultAlreadyBound(ResultStoreError):
    pass


_KNOWN_KINDS = {
    "check",
    "summary",
    "flow",
    "risk",
    "test_case",
    "test_case_group",
    "finding",
    "note",
    "unresolved",
    "unit_plan",
    "review_decision",
    "completion",
    "branch",
    "evidence",
    "scenario",
    "review_finding",
    "blackbox_translation",
}


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """Lock a small sidecar file on both Windows and POSIX hosts."""

    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            handle.write(b"0")
            handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def _resolved_data_root(value: str) -> str:
    return str(Path(value).resolve())


def _empty_result(binding: SourceBinding) -> NotesResult:
    return NotesResult(binding=binding, revision=0)


def initialize_result(path: str | Path, binding: SourceBinding) -> None:
    """Create the Graph-owned result shell exactly once."""

    path = Path(path)
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, _empty_result(binding).model_dump(mode="json"))


def _load(path: Path) -> NotesResult:
    try:
        raw = read_json(path)
    except FileNotFoundError as exc:
        raise ResultStoreError(f"result_path 不存在：{path}") from exc
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise ResultStoreError(f"result_path 不可读取：{path}: {exc}") from exc
    try:
        return NotesResult.model_validate(raw)
    except ValueError as exc:
        raise ResultStoreError(f"pangea-notes-v1 结果外壳损坏：{path}: {exc}") from exc


def read_result(path: str | Path) -> NotesResult:
    return _load(Path(path))


def supersession_map(result: NotesResult) -> dict[str, list[str]]:
    """Return explicit, valid record retirement links without judging prose."""

    known: set[str] = set()
    superseded_by: dict[str, list[str]] = {}
    for record in result.records:
        targets = record.supersedes
        if isinstance(targets, list):
            for target in targets:
                if isinstance(target, str) and target in known:
                    superseded_by.setdefault(target, []).append(record.record_id)
        known.add(record.record_id)
    return superseded_by


def active_records(result: NotesResult) -> list[NoteRecord]:
    superseded = supersession_map(result)
    return [record for record in result.records if record.record_id not in superseded]


def active_diagram_diagnostics(result: NotesResult) -> list[dict[str, Any]]:
    """Current diagnostics only; historical warnings remain in the saved result."""
    active = {record.record_id: record for record in active_records(result)}
    return [item for item in result.warnings
            if isinstance(item, dict) and item.get("kind") == "diagram_format_diagnostic"
            and item.get("record_id") in active
            and item.get("record_revision") == active[item["record_id"]].created_revision
            and all(item.get(key) == getattr(result.binding, key)
                    for key in ("run_id", "action_id", "task_id"))]


_RECORD_WARNING_KINDS = {
    "flow_path_hint", "risk_contract_hint", "planning_contract_hint", "check_contract_hint",
    "review_check_contract_hint", "review_check_reference_hint", "evidence_quote_mismatch",
    "diagram_format_diagnostic", "coverage_reference_hint", "readiness_hint", "source_fact_hint", "risk_falsifier_hint",
}


def retired_result_warnings(result: NotesResult) -> list[dict[str, Any]]:
    """Warnings proven to belong to explicitly retired records in this result.

    Legacy contract hints may omit revision; their result-local record_id is
    sufficient. Unknown warning shapes/kinds or conflicting explicit identities
    remain unresolved; a similar message is never a retirement proof.
    """
    retired = supersession_map(result)
    records = {record.record_id: record for record in result.records}
    return [warning for warning in result.warnings
            if isinstance(warning.get("kind"), str)
            and warning["kind"] in _RECORD_WARNING_KINDS
            and isinstance(warning.get("record_id"), str)
            and warning["record_id"] in retired
            and all(key not in warning or warning[key] == getattr(result.binding, key)
                    for key in ("run_id", "action_id", "task_id", "data_root"))
            and ("record_revision" not in warning
                 or warning["record_revision"] == records[warning["record_id"]].created_revision)
            and (warning.get("kind") != "diagram_format_diagnostic"
                 or "record_revision" in warning and all(
                     warning.get(key) == getattr(result.binding, key)
                     for key in ("run_id", "action_id", "task_id")))]


def current_result_warnings(result: NotesResult) -> list[dict[str, Any]]:
    """Current pending projection; never mutate the historical warnings list."""
    retired = retired_result_warnings(result)
    diagrams = active_diagram_diagnostics(result)
    return [warning for warning in result.warnings
            if (warning in diagrams if warning.get("kind") == "diagram_format_diagnostic"
                else warning not in retired)]


def current_warning_degradations(degradations: list, results: dict[str, NotesResult]) -> list:
    """Compatibility for old flattened validation warnings, scoped to exact action.

    Remove a mirrored message only if a verified result proves an identically
    worded record warning retired and no current warning has that same message.
    Unidentified legacy warnings and unrelated degradation kinds stay visible.
    """
    current = []
    for item in degradations:
        result = results.get(item.get("action_id")) if isinstance(item, dict) else None
        if (not isinstance(item, dict) or item.get("kind") != "agent_result_warning"
                or not isinstance(item.get("message"), str) or result is None
                or result.binding.action_id != item.get("action_id")):
            current.append(item)
            continue
        has_source = "source_warning" in item
        source = item["source_warning"] if has_source else item
        if has_source and (not isinstance(source, dict)
                           or not isinstance(source.get("record_id"), str)
                           or not source["record_id"].strip()
                           or not isinstance(source.get("kind"), str)
                           or source.get("kind") not in _RECORD_WARNING_KINDS
                           or ("message" in source and source["message"] != item["message"])
                           or ("record_revision" in source
                               and (type(source["record_revision"]) is not int or source["record_revision"] < 1))):
            current.append(item)
            continue
        if any(key in identity and identity[key] != getattr(result.binding, key)
               for identity in (item, source)
               for key in ("run_id", "action_id", "task_id", "data_root")):
            current.append(item)
            continue
        same_message = lambda warning: warning.get("message") == item["message"]
        record_revisions = {record.record_id: record.created_revision for record in result.records}
        retired = [warning for warning in retired_result_warnings(result) if same_message(warning)
                   and (not has_source or source["kind"] == warning.get("kind"))
                   and ("record_id" not in source or source["record_id"] == warning.get("record_id"))
                   and ("record_revision" not in source or source["record_revision"] == warning.get(
                       "record_revision", record_revisions.get(warning.get("record_id")) if has_source else None))]
        if not retired or any(same_message(warning) for warning in current_result_warnings(result)):
            current.append(item)
    return current


def _bound_warnings(warnings: list[dict], path: Path, binding: SourceBinding,
                    record_id: str, revision: int) -> list[dict]:
    return [{**warning, "record_id": record_id,
             **({"record_revision": revision} if warning.get("kind") == "coverage_reference_hint" else {}),
             **({"revision": revision, "record_revision": revision,
                 "result_path": str(path.resolve()), "data_root": binding.data_root, "run_id": binding.run_id,
                 "action_id": binding.action_id, "task_id": binding.task_id}
                if warning.get("kind") in {"diagram_format_diagnostic", "readiness_hint", "source_fact_hint", "risk_falsifier_hint"} else {})}
            for warning in warnings]


def copy_result_for_closure(original: NotesResult, binding: SourceBinding,
                            result_path: str | Path) -> NotesResult:
    """Explicit same-worker copy; preserve unresolved diagnostics in the new action.

    Source identities remain auditable. No task lookup, result search or semantic
    rewriting is allowed here; the Graph supplies both exact bindings and path.
    """
    if any(getattr(original.binding, key) != getattr(binding, key)
           for key in ("run_id", "task_id")) or _resolved_data_root(original.binding.data_root) != _resolved_data_root(binding.data_root):
        raise ResultStoreError("closure copy 必须属于同一 Run/data_root/原 worker")
    active = active_diagram_diagnostics(original)
    warnings = []
    for item in original.warnings:
        if item not in active:
            warnings.append(item)
            continue
        source_identity = {key: item[key] for key in (
            "result_path", "data_root", "run_id", "action_id", "task_id", "record_id", "record_revision") if key in item}
        warnings.extend(_bound_warnings([{**item, "source_diagnostic": source_identity}],
                        Path(result_path), binding, item["record_id"], item["record_revision"]))
    return original.model_copy(update={"binding": binding, "warnings": warnings,
                                       "last_record_write_at_ms": None, "completion": None, "receipts": {}})


def repair_result_shell(
    path: str | Path,
    binding: SourceBinding,
    records: list[dict[str, Any]],
    *,
    expected_sha256: str,
    record_contracts: dict[str, str] | None = None,
    context: ContractContext | None = None,
) -> dict[str, Any]:
    """Replace only an unreadable result shell using content resent by its bound Agent."""

    path = Path(path)
    if not isinstance(records, list):
        raise ResultStoreError("result_repair records 必须是 JSON array")
    lock_path = path.with_name(f".{path.name}.lock")
    with _file_lock(lock_path):
        try:
            _load(path)
        except ResultStoreError:
            pass
        else:
            raise ResultStoreError("result_path 当前可读取；请使用 result_write 局部修正")
        try:
            raw_bytes = path.read_bytes()
        except OSError as exc:
            raise ResultStoreError(f"result_path 无法读取原始字节：{path}") from exc
        actual_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        if expected_sha256 != actual_sha256:
            raise ResultStoreError(
                f"corrupt result 已变化：expected_sha256={expected_sha256} actual_sha256={actual_sha256}"
            )
        try:
            raw = json.loads(raw_bytes)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raw = None
        if isinstance(raw, dict) and isinstance(raw.get("binding"), dict):
            raw_binding = raw["binding"]
            for key in ("run_id", "action_id", "task_id"):
                value = raw_binding.get(key)
                if value not in {None, "pending", getattr(binding, key)}:
                    raise ResultStoreError(f"result binding {key} 损坏或不一致，不能自动恢复")

        _check_test_case_records(records, record_contracts)
        revision = 1 if records else 0
        generated: list[NoteRecord] = []
        warnings = []
        for offset, item in enumerate(records):
            if not isinstance(item, dict) or "body" not in item:
                raise ResultStoreError(f"record[{offset}] 必须包含 body")
            if context is not None:
                context.current_records = generated
                context.incoming_relates_to = item.get('relates_to', [])
            warnings.extend(_bound_warnings(_check_record_contract(offset, item.get("kind") or "note", item["body"], record_contracts, context), path, binding, f'rec-{offset + 1:06d}', revision))
            generated.append(NoteRecord(
                record_id=f"rec-{offset + 1:06d}",
                kind=str(item.get("kind") or "note"),
                body=item["body"],
                evidence=item.get("evidence", []),
                relates_to=item.get("relates_to", []),
                supersedes=item.get("supersedes", []),
                created_revision=revision,
            ))
        backup_path = path.with_name(f"{path.name}.corrupt-{actual_sha256[:12]}")
        if not backup_path.exists():
            backup_path.write_bytes(raw_bytes)
        restored = NotesResult(binding=binding, revision=revision, records=generated, warnings=warnings)
        write_json(path, restored.model_dump(mode="json"))
        return {
            "format_version": "pangea-notes-repair-v1",
            "revision": revision,
            "record_ids": [item.record_id for item in generated],
            "corrupt_sha256": actual_sha256,
            "backup_path": str(backup_path),
            "warnings": warnings,
            "diagram_diagnostics": active_diagram_diagnostics(restored),
        }


def _assert_binding(stored: NotesResult, binding: SourceBinding) -> NotesResult:
    if _resolved_data_root(stored.binding.data_root) != _resolved_data_root(binding.data_root):
        raise ResultStoreError("result binding data_root 不一致")
    if stored.binding.run_id != binding.run_id:
        raise ResultStoreError("result binding run_id 不一致")
    if stored.binding.action_id != binding.action_id:
        raise ResultStoreError("result binding action_id 不一致")
    # The Graph creates the shell before the host has a real task id.  The
    # first bound operation seals that one slot; a later caller cannot replace
    # it with another session.
    if stored.binding.task_id == "pending":
        return stored.model_copy(update={"binding": binding})
    if stored.binding.task_id != binding.task_id:
        raise ResultStoreError("result binding task_id 不一致")
    return stored


def _atomic_mutate(path: Path, mutate: Callable[[NotesResult], tuple[NotesResult, Any]]) -> Any:
    lock_path = path.with_name(f".{path.name}.lock")
    with _file_lock(lock_path):
        current = _load(path)
        updated, response = mutate(current)
        if updated.records != current.records:
            import time
            updated = updated.model_copy(update={"last_record_write_at_ms": int(time.time() * 1000)})
        if updated.model_dump(mode="json") != current.model_dump(mode="json"):
            path.parent.mkdir(parents=True, exist_ok=True)
            write_json(path, updated.model_dump(mode="json"))
        return response


def _check_revision(current: NotesResult, expected_revision: int) -> None:
    if not isinstance(expected_revision, int) or expected_revision < 0:
        raise ResultStoreError("expected_revision 必须是非负整数")
    if current.revision != expected_revision:
        raise RevisionConflict(Path("result_path"), expected_revision, current.revision)


def record_identity(record: NoteRecord) -> dict[str, Any]:
    """Copy explicit display fields for the worker; do not infer identity from prose."""
    identity = {"record_id": record.record_id, "kind": record.kind}
    if isinstance(record.body, dict):
        identity.update({
            key: record.body[key] for key in ("flow_id", "case_id", "title")
            if key in record.body
        })
    return identity


def append_records(
    path: str | Path,
    binding: SourceBinding,
    expected_revision: int,
    records: list[dict[str, Any]],
    *,
    request_id: str | None = None,
    record_contracts: dict[str, str] | None = None,
    context: ContractContext | None = None,
    request_fingerprint: str | None = None,
) -> dict[str, Any]:
    """Append a small batch and return generated record IDs and warnings."""

    path = Path(path)
    if not isinstance(records, list) or not records:
        raise ResultStoreError("result_write 至少需要一条 record")

    def mutate(current: NotesResult) -> tuple[NotesResult, dict[str, Any]]:
        current = _assert_binding(current, binding)
        if request_id and request_id in current.receipts:
            stored_fingerprint = current.receipts[request_id].get("request_fingerprint")
            if (request_fingerprint is not None or stored_fingerprint is not None) and stored_fingerprint != request_fingerprint:
                raise ResultStoreError("request_id 已用于其他载荷；请复用原载荷重试，修改内容须使用新的 request_id")
            return current, dict(current.receipts[request_id])
        _check_revision(current, expected_revision)
        _check_test_case_records(records, record_contracts)
        revision = current.revision + 1
        warnings: list[dict[str, Any]] = []
        generated: list[NoteRecord] = []
        next_number = len(current.records) + 1
        known_record_ids = {item.record_id for item in current.records}
        for offset, item in enumerate(records):
            if not isinstance(item, dict) or "body" not in item:
                raise ResultStoreError(f"record[{offset}] 必须包含 body")
            kind = item.get("kind", "note")
            if not isinstance(kind, str) or not kind:
                raise ResultStoreError(f"record[{offset}].kind 必须是非空字符串")
            if context is not None:
                context.current_records = [*current.records, *generated]
                context.incoming_relates_to = item.get('relates_to', [])
            warnings.extend(_bound_warnings(_check_record_contract(offset, kind, item["body"], record_contracts, context), path, binding, f'rec-{next_number:06d}', revision))
            if kind not in _KNOWN_KINDS:
                warnings.append({
                    "kind": "unknown_record_kind",
                    "record_index": offset,
                    "record_kind": kind,
                })
            evidence = item.get("evidence", [])
            relates_to = item.get("relates_to", [])
            if not isinstance(evidence, list):
                warnings.append({
                    "kind": "invalid_evidence_shape",
                    "record_index": offset,
                    "message": "evidence must be a list; original value preserved in record",
                    "original_value": evidence,
                })
            if not isinstance(relates_to, list):
                warnings.append({
                    "kind": "invalid_relation_shape",
                    "record_index": offset,
                    "message": "relates_to must be a list; original value preserved in record",
                    "original_value": relates_to,
                })
            supersedes = item.get("supersedes", [])
            if not isinstance(supersedes, list) or any(
                not isinstance(target, str) or not target for target in supersedes
            ):
                warnings.append({
                    "kind": "invalid_supersedes_shape",
                    "record_index": offset,
                    "message": "supersedes must be an array of prior record_id strings; original value preserved",
                    "original_value": supersedes,
                })
            elif len(set(supersedes)) != len(supersedes):
                warnings.append({
                    "kind": "duplicate_supersedes_record_id",
                    "record_index": offset,
                    "record_ids": supersedes,
                })
            if isinstance(supersedes, list):
                for target in supersedes:
                    if isinstance(target, str) and target not in known_record_ids:
                        warnings.append({
                            "kind": "unknown_supersedes_record_id",
                            "record_index": offset,
                            "record_id": target,
                            "message": "supersedes only affects an earlier record in this result",
                        })
            record_id = f"rec-{next_number:06d}"
            generated.append(NoteRecord(
                record_id=record_id,
                body=item["body"],
                kind=kind,
                evidence=evidence,
                relates_to=relates_to,
                supersedes=supersedes,
                created_revision=revision,
            ))
            known_record_ids.add(record_id)
            next_number += 1
        updated = current.model_copy(update={
            "revision": revision,
            "records": [*current.records, *generated],
            "warnings": [*current.warnings, *warnings],
        })
        response = {
            "format_version": "pangea-notes-v1",
            "revision": revision,
            "record_ids": [item.record_id for item in generated],
            "warnings": warnings,
        }
        retired = set(supersession_map(updated)) - set(supersession_map(current))
        response["retired_records"] = [
            record_identity(item) for item in updated.records if item.record_id in retired
        ]
        response["created_records"] = [record_identity(item) for item in generated]
        response["diagram_diagnostics"] = active_diagram_diagnostics(updated)
        if request_fingerprint is not None:
            response["request_fingerprint"] = request_fingerprint
        if any(item.get("classification") in {"invalid", "missing"} for item in response["diagram_diagnostics"]):
            response["diagram_repair_hint"] = {
                "result_path": str(path.resolve()), "run_id": binding.run_id,
                "action_id": binding.action_id, "task_id": binding.task_id,
                "message": "内容已保存。请在本轮按 field/code 局部修正，使用 supersedes 指向原 record_id 后写回同一 result_path；保留有效内容。提示不触发自动续接；未修正项交既有 Review/closure。",
            }
        if request_id:
            receipts = {**updated.receipts, request_id: response}
            updated = updated.model_copy(update={"receipts": receipts})
        return updated, response

    try:
        return _atomic_mutate(path, mutate)
    except RevisionConflict as exc:
        # Keep the real result path in the error for client diagnostics.
        exc.path = path
        exc.args = (
            f"result revision conflict: expected={exc.expected_revision} "
            f"current={exc.current_revision} path={path}",
        )
        raise


def declare_completion(
    path: str | Path,
    binding: SourceBinding,
    expected_revision: int,
    *,
    complete: bool,
    note: str = "",
    request_id: str | None = None,
) -> dict[str, Any]:
    path = Path(path)

    def mutate(current: NotesResult) -> tuple[NotesResult, dict[str, Any]]:
        current = _assert_binding(current, binding)
        if request_id and request_id in current.receipts:
            if current.receipts[request_id].get("request_fingerprint") is not None:
                raise ResultStoreError("request_id 已用于规划载荷，不能用于 work-finish；请为完成声明使用新的 request_id")
            return current, dict(current.receipts[request_id])
        _check_revision(current, expected_revision)
        updated = current.model_copy(update={
            "revision": current.revision + 1,
            "completion": CompletionDeclaration(
                complete=bool(complete),
                note=str(note),
                declared_revision=current.revision + 1,
            ),
        })
        response = {
            "format_version": "pangea-notes-v1",
            "revision": updated.revision,
            "complete": bool(complete),
            "diagram_diagnostics": active_diagram_diagnostics(updated),
        }
        if request_id:
            updated = updated.model_copy(update={
                "receipts": {**updated.receipts, request_id: response},
            })
        return updated, response

    try:
        return _atomic_mutate(path, mutate)
    except RevisionConflict as exc:
        exc.path = path
        exc.args = (
            f"result revision conflict: expected={exc.expected_revision} "
            f"current={exc.current_revision} path={path}",
        )
        raise


def read_records(
    path: str | Path,
    binding: SourceBinding | None = None,
    *,
    record_id: str | None = None,
    cursor: int = 0,
    limit: int = 100,
) -> dict[str, Any]:
    result = _load(Path(path))
    if binding is not None:
        result = _assert_binding(result, binding)
    if cursor < 0 or limit < 1 or limit > 500:
        raise ResultStoreError("result_read cursor/limit 无效")
    superseded_by = supersession_map(result)
    records = result.records
    if record_id:
        records = [item for item in records if item.record_id == record_id]
    else:
        records = records[cursor : cursor + limit]
    next_cursor = None
    if not record_id and cursor + len(records) < len(result.records):
        next_cursor = cursor + len(records)
    record_views = []
    for item in records:
        view = item.model_dump(mode="json")
        replacements = superseded_by.get(item.record_id, [])
        view["active"] = not replacements
        view["superseded_by"] = replacements
        record_views.append(view)
    return {
        "format_version": "pangea-notes-v1",
        "binding": result.binding.model_dump(mode="json"),
        "revision": result.revision,
        "records": record_views,
        "completion": result.completion.model_dump(mode="json") if result.completion else None,
        "warnings": result.warnings,
        "current_warnings": current_result_warnings(result),
        "diagram_diagnostics": active_diagram_diagnostics(result),
        "active_record_count": len(active_records(result)),
        "superseded_record_ids": sorted(superseded_by),
        "next_cursor": next_cursor,
    }


def _compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _page_token(value: dict[str, Any]) -> str:
    context_sha256 = value.get("context_sha256")
    item_index = value.get("item_index")
    char_offset = value.get("char_offset")
    if (
        isinstance(context_sha256, str)
        and len(context_sha256) == 64
        and all(character in "0123456789abcdef" for character in context_sha256)
        and isinstance(item_index, int)
        and isinstance(char_offset, int)
    ):
        line_start = value.get("line_start")
        line_end = value.get("line_end")
        if isinstance(line_start, int) and isinstance(line_end, int):
            return (
                f"p2.{item_index}.{char_offset}.{context_sha256[:24]}."
                f"{line_start}.{line_end}"
            )
        # A short, punctuation-light token is less likely to be corrupted by
        # an Agent than a base64-encoded JSON blob.  The 96-bit SHA prefix
        # still binds the position to the exact selection and revision.
        return f"p1.{item_index}.{char_offset}.{context_sha256[:24]}"
    raw = _compact_json(value).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _read_page_token(value: str) -> dict[str, Any]:
    if value.startswith("p2."):
        parts = value.split(".")
        if len(parts) != 6:
            raise ResultStoreError("compact page_token 无效")
        _, raw_item_index, raw_char_offset, context_prefix, raw_line_start, raw_line_end = parts
        try:
            item_index = int(raw_item_index)
            char_offset = int(raw_char_offset)
            line_start = int(raw_line_start)
            line_end = int(raw_line_end)
        except ValueError as exc:
            raise ResultStoreError("compact page_token 无效") from exc
        if (
            len(context_prefix) != 24
            or any(character not in "0123456789abcdef" for character in context_prefix)
            or line_start < 1
            or line_end < line_start
        ):
            raise ResultStoreError("compact page_token 无效")
        return {
            "context_sha256": context_prefix,
            "item_index": item_index,
            "char_offset": char_offset,
            "line_start": line_start,
            "line_end": line_end,
        }
    if value.startswith("p1."):
        parts = value.split(".")
        if len(parts) != 4:
            raise ResultStoreError("compact page_token 无效")
        _, raw_item_index, raw_char_offset, context_prefix = parts
        try:
            item_index = int(raw_item_index)
            char_offset = int(raw_char_offset)
        except ValueError as exc:
            raise ResultStoreError("compact page_token 无效") from exc
        if (
            len(context_prefix) != 24
            or any(character not in "0123456789abcdef" for character in context_prefix)
        ):
            raise ResultStoreError("compact page_token 无效")
        return {
            "context_sha256": context_prefix,
            "item_index": item_index,
            "char_offset": char_offset,
        }
    try:
        raw = base64.urlsafe_b64decode(value.encode("ascii") + b"===")
        decoded = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
        raise ResultStoreError("compact page_token 无效") from exc
    if not isinstance(decoded, dict):
        raise ResultStoreError("compact page_token 无效")
    return decoded


def compact_page_resume(page_token: str | None) -> dict[str, int]:
    """Return token-owned source range fields without weakening context checks."""

    if not page_token:
        return {}
    token = _read_page_token(page_token)
    line_start = token.get("line_start")
    line_end = token.get("line_end")
    if isinstance(line_start, int) and isinstance(line_end, int):
        return {"line_start": line_start, "line_end": line_end}
    return {}


def source_text_page(
    *, metadata: dict[str, Any], lines: list[str], token_context: dict[str, Any],
    page_token: str | None, max_chars: int,
) -> dict[str, Any]:
    """Bound numbered source text without dropping a long line or its position."""
    if not isinstance(max_chars, int) or not 1000 <= max_chars <= 24000:
        raise ResultStoreError("text max_chars 必须在 1000 到 24000 之间")
    digest = hashlib.sha256(_compact_json(token_context).encode("utf-8")).hexdigest()
    position, offset = 0, 0
    if page_token:
        token = _read_page_token(page_token)
        if token.get("context_sha256") != digest[:24]:
            raise ResultStoreError("text page_token 与当前读取条件不一致")
        position, offset = token.get("item_index"), token.get("char_offset")
    if (not isinstance(position, int) or not isinstance(offset, int)
            or position < 0 or position > len(lines) or offset < 0
            or (offset and (position >= len(lines) or offset >= len(lines[position])))):
        raise ResultStoreError("text page_token 位置无效")
    start = token_context["line_start"]

    def response(last: int, fragment: dict | None = None) -> dict:
        next_index = last
        next_offset = 0
        if fragment and not fragment["complete"]:
            next_index, next_offset = position, fragment["char_end"]
        token = None if next_index >= len(lines) else _page_token({
            "context_sha256": digest, "item_index": next_index, "char_offset": next_offset,
            "line_start": start, "line_end": token_context["line_end"],
        })
        first_line = start + position
        last_line = first_line if fragment else start + last - 1
        handle = f'{metadata["repo_id"]}:{metadata["path"]}:{first_line}-{last_line}' if last_line >= first_line else None
        if fragment:
            handle += f':chars={fragment["char_start"]}-{fragment["char_end"]}'
        next_read = None
        if token:
            next_read = {"repo_id": metadata["repo_id"], "path": metadata["path"],
                         "page_token": token}
            if token_context.get("region_id"):
                next_read["region_id"] = token_context["region_id"]
        return {**metadata, "line_start": first_line, "line_end": last_line,
                "requested_range": {"line_start": start, "line_end": token_context["line_end"]},
                "request_complete": token is None, "next_read": next_read,
                "text": "" if fragment else "\n".join(f"{start+i}: {lines[i]}" for i in range(position, last)),
                "line_fragment": fragment, "evidence_handle": handle, "next_page_token": token}

    best = None
    if not offset:
        low, high = position, len(lines)
        while low <= high:
            last = (low + high) // 2
            candidate = response(last)
            if len(_compact_json(candidate)) <= max_chars:
                best = candidate
                low = last + 1
            else:
                high = last - 1
        if best and (best["line_end"] >= best["line_start"] or position == len(lines)):
            return best
    if position >= len(lines):
        raise ResultStoreError("text metadata 超出字符预算")
    best = None
    low, high = offset + 1, len(lines[position])
    while low <= high:
        end = (low + high) // 2
        candidate = response(position + 1, {
            "line": start + position, "char_start": offset, "char_end": end,
            "complete": end == len(lines[position]), "text": lines[position][offset:end],
        })
        if len(_compact_json(candidate)) <= max_chars:
            best = candidate
            low = end + 1
        else:
            high = end - 1
    if best is None:
        raise ResultStoreError("text metadata 超出字符预算，无法返回源码片段")
    return best


def compact_items_page(
    *,
    metadata: dict[str, Any],
    items: list[dict[str, Any]],
    token_context: dict[str, Any],
    page_token: str | None,
    max_chars: int,
) -> dict[str, Any]:
    """Return a bounded, lossless page of JSON items.

    Whole items are returned whenever they fit.  A single oversized item is
    exposed as a JSON-text fragment whose pieces can be concatenated before
    parsing.  The token binds the page position to the exact read selection.
    """

    if not isinstance(max_chars, int) or max_chars < 1_000 or max_chars > 24_000:
        raise ResultStoreError("compact max_chars 必须在 1000 到 24000 之间")
    item_index = 0
    char_offset = 0
    context_sha256 = hashlib.sha256(_compact_json(token_context).encode("utf-8")).hexdigest()
    if page_token:
        token = _read_page_token(page_token)
        token_context_sha256 = token.get("context_sha256")
        if (
            not isinstance(token_context_sha256, str)
            or not context_sha256.startswith(token_context_sha256)
        ):
            raise ResultStoreError("compact page_token 与当前读取条件或 revision 不一致；请移除 page_token 从头读取")
        item_index = token.get("item_index")
        char_offset = token.get("char_offset")
        if not isinstance(item_index, int) or not isinstance(char_offset, int):
            raise ResultStoreError("compact page_token 位置无效")
    if item_index < 0 or item_index > len(items) or char_offset < 0:
        raise ResultStoreError("compact page_token 位置无效")

    def make_token(index: int, offset: int) -> str | None:
        if index >= len(items):
            return None
        value = {
            "context_sha256": context_sha256,
            "item_index": index,
            "char_offset": offset,
        }
        if token_context.get("kind") == "source-read":
            value["line_start"] = token_context.get("line_start")
            value["line_end"] = token_context.get("line_end")
        return _page_token(value)

    def response(
        page_items: list[dict[str, Any]],
        fragment: dict[str, Any] | None,
        next_index: int,
        next_offset: int,
    ) -> dict[str, Any]:
        return {
            **metadata,
            "items": page_items,
            "item_fragment": fragment,
            "next_page_token": make_token(next_index, next_offset),
        }

    page_items: list[dict[str, Any]] = []
    current = item_index
    if char_offset:
        if current >= len(items):
            raise ResultStoreError("compact page_token 片段位置无效")
        serialized = _compact_json(items[current])
        if char_offset >= len(serialized):
            raise ResultStoreError("compact page_token 片段位置无效")
        low, high = char_offset + 1, len(serialized)
        best: dict[str, Any] | None = None
        while low <= high:
            end = (low + high) // 2
            next_index = current + 1 if end == len(serialized) else current
            next_offset = 0 if end == len(serialized) else end
            fragment = {
                "item_index": current,
                "char_start": char_offset,
                "char_end": end,
                "complete": end == len(serialized),
                "text": serialized[char_offset:end],
            }
            candidate = response([], fragment, next_index, next_offset)
            if len(_compact_json(candidate)) <= max_chars:
                best = candidate
                low = end + 1
            else:
                high = end - 1
        if best is None:
            raise ResultStoreError("compact max_chars 太小，无法返回片段元数据")
        return best

    while current < len(items):
        candidate_items = [*page_items, items[current]]
        candidate = response(candidate_items, None, current + 1, 0)
        if len(_compact_json(candidate)) <= max_chars:
            page_items = candidate_items
            current += 1
            continue
        break
    if page_items or current >= len(items):
        return response(page_items, None, current, 0)

    serialized = _compact_json(items[current])
    low, high = 1, len(serialized)
    best: dict[str, Any] | None = None
    while low <= high:
        end = (low + high) // 2
        next_index = current + 1 if end == len(serialized) else current
        next_offset = 0 if end == len(serialized) else end
        fragment = {
            "item_index": current,
            "char_start": 0,
            "char_end": end,
            "complete": end == len(serialized),
            "text": serialized[:end],
        }
        candidate = response([], fragment, next_index, next_offset)
        if len(_compact_json(candidate)) <= max_chars:
            best = candidate
            low = end + 1
        else:
            high = end - 1
    if best is None:
        raise ResultStoreError("compact max_chars 太小，无法返回片段元数据")
    return best


def read_records_compact(
    path: str | Path,
    binding: SourceBinding,
    *,
    record_id: str | None = None,
    include_history: bool = False,
    page_token: str | None = None,
    max_chars: int = 12_000,
) -> dict[str, Any]:
    result = _assert_binding(_load(Path(path)), binding)
    superseded_by = supersession_map(result)
    if record_id:
        selected = [item for item in result.records if item.record_id == record_id]
    elif include_history:
        selected = list(result.records)
    else:
        selected = active_records(result)
    items: list[dict[str, Any]] = []
    for record in selected:
        view = record.model_dump(mode="json")
        replacements = superseded_by.get(record.record_id, [])
        view["active"] = not replacements
        view["superseded_by"] = replacements
        items.append({"item_type": "record", "value": view})
    if result.completion is not None:
        items.append({
            "item_type": "completion",
            "value": result.completion.model_dump(mode="json"),
        })
    if include_history:
        items.extend({"item_type": "warning", "value": item} for item in result.warnings)
    else:
        items.extend({"item_type": "warning", "value": item}
                     for item in current_result_warnings(result)
                     if not record_id or item.get("record_id") == record_id)
    metadata = {
        "format_version": "pangea-notes-compact-v1",
        "binding": result.binding.model_dump(mode="json"),
        "revision": result.revision,
        "total_record_count": len(result.records),
        "active_record_count": len(active_records(result)),
        "warning_count": len(result.warnings if include_history else current_result_warnings(result)),
        "historical_warning_count": len(result.warnings),
        "completion_complete": result.completion.complete if result.completion else False,
        "completion_declared_revision": (
            result.completion.declared_revision if result.completion else None
        ),
        "include_history": bool(include_history),
    }
    context = {
        "kind": "result",
        "warning_projection_version": WARNING_PROJECTION_VERSION,
        "run_id": binding.run_id,
        "action_id": binding.action_id,
        "task_id": binding.task_id,
        "revision": result.revision,
        "record_id": record_id,
        "include_history": bool(include_history),
    }
    return compact_items_page(
        metadata=metadata,
        items=items,
        token_context=context,
        page_token=page_token,
        max_chars=max_chars,
    )


def is_empty_result(path: str | Path) -> bool:
    result = _load(Path(path))
    return not result.records and result.completion is None
