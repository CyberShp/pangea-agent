"""Deterministic per-run freezing of externalized formal test & fault capabilities."""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

from pangea_agent.agent_io import read_json, write_json

FORMAT_VERSION = "test-capabilities-v1"
FROZEN_FILENAME = "test-capabilities.json"

_CARD_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$", re.IGNORECASE)
_IPV4_RE = re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b")
_SECRET_ARG_RE = re.compile(r"(sshpass\s+-p\s+|(?:--password|password=)\s*)(\S+)", re.IGNORECASE)
_SAFE_LOOPBACK_IPS = frozenset({"127.0.0.1", "0.0.0.0", "255.255.255.255"})


def _clean_text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _scrub_literals(text: str) -> str:
    if not text:
        return ""

    def _replace_ip(match: re.Match[str]) -> str:
        ip = match.group(0)
        return ip if ip in _SAFE_LOOPBACK_IPS else "${env.ip}"

    scrubbed = _IPV4_RE.sub(_replace_ip, text)
    scrubbed = _SECRET_ARG_RE.sub(r"\1<REDACTED>", scrubbed)
    return scrubbed


def _clean_list(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    seen: set[str] = set()
    result: list[str] = []
    for raw in values:
        item = _scrub_literals(_clean_text(raw))
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _summarize_steps(slot: Any, *, max_items: int = 4, max_chars: int = 240) -> list[str]:
    raw_items = [slot] if isinstance(slot, (str, dict)) else (slot if isinstance(slot, list) else [])
    summaries: list[str] = []
    for entry in raw_items:
        if len(summaries) >= max_items:
            break
        text = ""
        if isinstance(entry, str):
            text = _clean_text(entry)
        elif isinstance(entry, dict):
            target = _clean_text(entry.get("target_role") or entry.get("target"))
            action = _clean_text(entry.get("command") or entry.get("path"))
            expect = _clean_text(entry.get("expect"))
            parts = []
            if target:
                parts.append(f"[{target}]")
            if action:
                parts.append(action)
            if expect:
                parts.append(f"(预期: {expect})")
            text = " ".join(parts)
        text = _scrub_literals(re.sub(r"\s+", " ", text).strip())
        if not text:
            continue
        if len(text) > max_chars:
            text = text[: max_chars - 1].rstrip() + "…"
        summaries.append(text)
    return summaries


def has_valid_formal_stamp(card: Any) -> bool:
    """Mirror KnowledgePack Gate-4 formal stamp check (verified / human_attested only)."""
    if not isinstance(card, dict):
        return False
    card_id = _clean_text(card.get("id"))
    if not _CARD_ID_RE.match(card_id):
        return False
    if not (_clean_text(card.get("title")) and _clean_text(card.get("domain")) and _clean_text(card.get("intent"))):
        return False
    status = _clean_text(card.get("status"))
    if status == "verified":
        proof = card.get("proof") if isinstance(card.get("proof"), dict) else {}
        sha = _clean_text(proof.get("transcript_sha256"))
        cmd_ids = [
            item.strip()
            for item in (proof.get("command_ids") if isinstance(proof.get("command_ids"), list) else [])
            if isinstance(item, str) and item.strip()
        ]
        return bool(_SHA256_RE.match(sha) and cmd_ids)
    if status == "human_attested":
        attestation = card.get("attestation") if isinstance(card.get("attestation"), dict) else {}
        return bool(_clean_text(attestation.get("attested_by")) and _clean_text(attestation.get("reason")))
    return False


def resolve_knowledge_pack_dir(data_root: str | Path) -> tuple[Path, str]:
    """Resolve the active Knowledge Pack directory deterministically without network or subprocess calls."""
    root = Path(data_root).resolve()
    settings_path = root / ".pangea" / "verify-settings.json"
    if settings_path.is_file():
        try:
            stored = json.loads(settings_path.read_text(encoding="utf-8"))
            configured = _clean_text(stored.get("knowledge_pack_dir")) if isinstance(stored, dict) else ""
            if configured:
                return Path(configured).resolve(), "verify_settings"
        except (OSError, ValueError, TypeError):
            pass
    env_override = _clean_text(os.environ.get("PANGEA_VERIFY_KNOWLEDGE_PACK"))
    if env_override:
        return Path(env_override).resolve(), "env"
    return (root / "knowledge-pack").resolve(), "default"


def _distill_card(card: dict[str, Any]) -> dict[str, Any]:
    side_effect = "mutating" if card.get("side_effect") == "mutating" else "readonly"
    entry: dict[str, Any] = {
        "id": _clean_text(card["id"]),
        "title": _scrub_literals(_clean_text(card["title"])),
        "domain": _scrub_literals(_clean_text(card["domain"])),
        "intent": _scrub_literals(_clean_text(card["intent"])),
        "source_modules": _clean_list(card.get("source_modules")),
        "required_roles": _clean_list(card.get("required_roles")),
        "side_effect": side_effect,
        "status": _clean_text(card["status"]),
        "parameters": _clean_list(card.get("parameters")),
        "precheck_summary": _summarize_steps(card.get("precheck")),
        "action_summary": _summarize_steps(card.get("execute")),
        "observation_summary": _summarize_steps(card.get("verify_effect")),
        "cleanup_summary": _summarize_steps(card.get("cleanup")),
    }
    version_match = _scrub_literals(_clean_text(card.get("version_match")))
    if version_match:
        entry["version_match"] = version_match
    notes = _scrub_literals(_clean_text(card.get("notes")))
    if notes:
        entry["notes"] = notes[:300]
    return entry


def _read_tier_cards(tier_dir: Path) -> list[dict[str, Any]]:
    if not tier_dir.is_dir():
        return []
    cards: list[dict[str, Any]] = []
    try:
        paths = sorted(p for p in tier_dir.iterdir() if p.is_file() and not p.is_symlink() and p.suffix == ".json")
    except OSError:
        return []
    for card_path in paths:
        try:
            parsed = json.loads(card_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        if has_valid_formal_stamp(parsed):
            cards.append(parsed)
    return cards


def freeze_test_capabilities(
    data_root: str | Path,
    run_dir: Path,
    *,
    incremental: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Freeze formal externalized test/fault capabilities into Run inputs once at preparation time."""
    target = run_dir / "inputs" / FROZEN_FILENAME
    if target.is_file():
        return read_json(target)

    if incremental and incremental.get("request", {}).get("mode") == "supplement":
        parent_file = Path(incremental["root"]) / FROZEN_FILENAME
        if parent_file.is_file():
            inherited = read_json(parent_file)
            snapshot = {
                **inherited,
                "inherited_from_run_id": incremental["request"].get("parent_run_id"),
            }
            write_json(target, snapshot)
            return snapshot

    pack_dir, source_kind = resolve_knowledge_pack_dir(data_root)
    by_id: dict[str, dict[str, Any]] = {}
    # Precedence: verified > human_attested (drafts are never frozen).
    for tier in ("attested", "verified"):
        for raw_card in _read_tier_cards(pack_dir / "cards" / tier):
            distilled = _distill_card(raw_card)
            by_id[distilled["id"]] = distilled

    items = [by_id[key] for key in sorted(by_id)]
    canonical = json.dumps(items, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    content_sha256 = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    snapshot = {
        "format_version": FORMAT_VERSION,
        "source_kind": source_kind,
        "content_sha256": content_sha256,
        "count": len(items),
        "usage": (
            "本目录为当前环境外置测试与故障手段摘要（仅含已背书/已实测正式卡片）。"
            "仅当被测源码存在对应的外部事件、异常分支、重连恢复或健康巡检逻辑时按需选用；"
            "严禁向无关源码模块强行套用目录中的故障手段。"
        ),
        "items": items,
    }
    write_json(target, snapshot)
    return snapshot


def attach_test_capabilities(run_dir: Path, task: dict[str, Any]) -> None:
    """Attach frozen test_capabilities input to task.inputs only when non-empty."""
    target = run_dir / "inputs" / FROZEN_FILENAME
    if not target.is_file():
        return
    try:
        snapshot = read_json(target)
    except Exception:
        return
    items = snapshot.get("items") if isinstance(snapshot, dict) else None
    if not isinstance(items, list) or not items:
        return
    inputs = task.setdefault("inputs", [])
    if any(isinstance(entry, dict) and entry.get("input_id") == "test_capabilities" for entry in inputs):
        return
    inputs.append({
        "input_id": "test_capabilities",
        "path": str(target),
        "label": "外置可用测试与故障手段目录（仅在源码分支对应时按需选用，严禁生搬硬套）",
    })
