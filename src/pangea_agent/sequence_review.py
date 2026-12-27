"""Check review coverage against frozen record coordinates. Reviewer judges semantics."""


def _missing_fields(flows, review_records, version_set_id, unit_id):
    covered = set()
    for record in review_records:
        note = record.body
        if (record.kind != "note" or not isinstance(note, dict)
                or note.get("format_version") != "sequence-path-review-v1"
                or note.get("version_set_id") != version_set_id or note.get("unit_id") != unit_id
                or not isinstance(note.get("record_id"), str)):
            continue
        checks = note.get("checks")
        for check in checks if isinstance(checks, list) else []:
            if (isinstance(check, dict) and isinstance(check.get("field"), str)
                    and isinstance(check.get("basis"), str) and check["basis"].strip()):
                covered.add((note["record_id"], check["field"]))

    missing = []
    for record in flows:
        if record.kind != "flow" or not isinstance(record.body, dict):
            continue
        paths = record.body.get("paths")
        fields = [f"paths[{i}]" for i in range(len(paths))] if isinstance(paths, list) else []
        sequence = record.body.get("sequence")
        fragments = sequence.get("fragments") if isinstance(sequence, dict) else None
        for i, fragment in enumerate(fragments if isinstance(fragments, list) else []):
            operands = fragment.get("operands") if isinstance(fragment, dict) else None
            if isinstance(operands, list):
                fields.extend(f"sequence.fragments[{i}].operands[{j}]" for j in range(len(operands)))
        absent = [field for field in fields or ["sequence"] if (record.record_id, field) not in covered]
        if absent:
            missing.append((record.record_id, absent))
    return missing


def _messages(missing, unit_id):
    return [f"{unit_id}/{rid} 缺少时序对照依据：{', '.join(fields)}" for rid, fields in missing]


def missing_sequence_checks(flows, review_records, version_set_id, unit_id):
    return _messages(_missing_fields(flows, review_records, version_set_id, unit_id), unit_id)


def sequence_closure(task):
    return (task.get("task_type") == "source_first_closure"
            and (task.get("record_contracts") or {}).get("sequence_review") == "sequence-path-review-v1")


def closure_sequence_feedback(task, records, action_id, record_id=None):
    """Use active records only. The Graph retains all errors; workers see a bounded first batch."""
    base = task.get("base_revision")
    if not sequence_closure(task) or not isinstance(base, int):
        return [], None
    changed_ready = (r for r in records if r.created_revision > base
                     and r.kind == "flow" and (not record_id or record_id == r.record_id)
                     and isinstance(r.body, dict) and isinstance(r.body.get("sequence"), dict)
                     and r.body["sequence"].get("status") == "ready")
    unit_id = task.get("unit_id")
    missing = _missing_fields(changed_ready, records, action_id, unit_id)
    if not missing:
        return [], None
    count = sum(len(fields) for _, fields in missing)
    batch = []
    for rid, fields in missing:
        batch.extend({"record_id": rid, "field": field} for field in fields[:24 - len(batch)])
        if len(batch) == 24:
            break
    return _messages(missing, unit_id), {
        "format_version": "sequence-path-review-v1", "version_set_id": action_id,
        "unit_id": unit_id, "missing_count": count, "missing": batch, "truncated": count > len(batch),
    }
