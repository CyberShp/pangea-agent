"""Acquire coverage through the installation's private, read-only query skill."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import copy
from pathlib import Path
from uuid import uuid4

from pangea_agent.agent_io import write_json


QUERY_SCRIPT = "scripts/coverage_query.py"


def local_query_skill(skill_root: str | None = None) -> dict:
    """An explicit host binding, including an unusable one, supersedes legacy discovery."""
    if skill_root is None:
        mount = os.environ.get("PANGEA_LOCAL_SKILLS_ROOT")
        skill_root = str(Path(mount) / "coverage-query") if mount else ""
    root = Path(skill_root) if skill_root and Path(skill_root).is_absolute() else None
    missing = []
    for item in ("SKILL.md", QUERY_SCRIPT):
        try:
            if root is not None:
                # The mount itself may be redirected. Neither package nor entry points
                # may traverse a symlink or junction to a different installation.
                file = root / item
                expected = root.parent.resolve(strict=True) / root.name / item
                if file.resolve(strict=True) == expected and file.is_file():
                    continue
        except (OSError, RuntimeError, ValueError):
            pass  # An offline optional package must not break system capabilities.
        missing.append(item)
    return {
        "available": not missing,
        "name": root.name if root else "",
        "root_path": str(root) if root else None,
        "placement": str(root) if root else "请在设置中选择覆盖率查询技能包",
        "missing_files": missing,
    }


def _literal(flag: str, value: str) -> list[str]:
    return [f"{flag}={value}"] if value.startswith("-") else [flag, value]


def _platform_identity(data: dict) -> dict:
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    return {"product": data.get("product", meta.get("product")),
            "c_version": data.get("c_version", data.get("version", meta.get("c_version", meta.get("version")))),
            "b_version": data.get("b_version", meta.get("b_version"))}


def _query_identity(query: dict, data: dict, resolution: dict) -> dict:
    """Compare actual fields with the request or the platform's explicit resolution."""
    requested = _platform_identity(query)
    actual = _platform_identity(data)
    # The desktop contract uses flat product/version for the resolved object.
    # Some packages additionally echo both requested and resolved identities.
    mapped_from = resolution.get("requested", requested)
    mapped_to = resolution.get("resolved") or resolution.get("matched") or resolution
    mapped_from = _platform_identity(mapped_from) if isinstance(mapped_from, dict) else {}
    mapped_to = _platform_identity(mapped_to) if isinstance(mapped_to, dict) else {}
    conflicts, missing, aliases = [], [], []

    def normalized(value):
        return str(value).strip().casefold() if value is not None else ""

    for key, value in requested.items():
        if not normalized(value):
            continue
        returned = normalized(actual[key])
        if not returned:
            missing.append(key)
        elif returned != normalized(value):
            if (resolution.get("status") == "matched"
                    and normalized(mapped_from.get(key)) == normalized(value)
                    and normalized(mapped_to.get(key)) == returned):
                aliases.append(key)
            else:
                conflicts.append(key)
    return {"requested": requested, "actual": actual, "conflicts": conflicts,
            "missing": missing, "aliases": aliases,
            "status": "mismatch" if conflicts else "unverified" if missing or aliases else "matched"}


def query_coverage(data_root: str, query: dict, *, timeout: float = 300, skill_root: str | None = None) -> dict:
    """Paginated combined query; keep acquisition facts separate from analysis verdicts."""
    from pangea_agent.assets import import_asset, prepare_asset_extraction, asset_detail
    from pangea_agent.documents.coverage import parse_coverage_combined

    query = dict(query)
    scope = query.get("scope") or query.get("module") or ""
    if not isinstance(scope, str):
        raise ValueError("scope 必须是字符串")
    query["scope"] = scope.replace("\\", "/").strip().strip("/")
    for key in ("product", "c_version", "scope"):
        if not isinstance(query.get(key), str) or not query[key].strip():
            raise ValueError(f"覆盖率查询缺少 {key}")
    if not isinstance(query.get("b_version", ""), str):
        raise ValueError("b_version 必须是字符串")
    query = {**query, "b_version": query.get("b_version", ""), "recursive": query.get("recursive", True), "source": query.get("source") or "summary"}
    capability = local_query_skill(skill_root)
    if not capability["available"]:
        raise ValueError(f"覆盖率技能目录 {capability['placement']} 缺少或无法读取 {', '.join(capability['missing_files'])}")
    folder = Path(data_root).resolve() / "coverage" / "queries" / uuid4().hex
    folder.mkdir(parents=True)
    write_json(folder / "query.json", query)
    output = folder / "combined.json"
    argv = [sys.executable, str(Path(capability["root_path"]) / QUERY_SCRIPT), "combined",
            *_literal("--product", query["product"]), *_literal("--version", query["c_version"]),
            *_literal("--scope", query["scope"]), "--recursive" if query["recursive"] else "--no-recursive"]
    if query["b_version"]:
        argv += _literal("--b-version", query["b_version"])
    result = {"status": "error", "asset": None, "query_input": query,
              "raw_path": str(output), "stderr_path": str(folder / "query-stderr.log")}
    try:
        data, exit_code = collect_pages(argv, folder, timeout)
        write_json(output, data)
        result["exit_code"] = exit_code
        if not isinstance(data, dict) or data.get("status") not in {"success", "partial", "no_data", "scope_not_found", "error"}:
            raise ValueError("查询未返回含有效 status 的 combined JSON")
        for key in ("sources", "missing", "warnings"):
            if key in data and not isinstance(data[key], list):
                raise ValueError(f"combined.{key} 必须是数组")
        result.update({key: data.get(key) for key in ("status", "message", "query_resolution")})
        result.update({key: data.get(key) for key in ("scope", "summary", "pagination", "snapshot", "source_semantics")})
        result["sources"] = data.get("snapshot", {}).get("sources", data.get("sources", []))
        result["missing"] = data.get("missing", [])
        result["warnings"] = list(data.get("warnings") or [])
        resolution = data.get("query_resolution") or {}
        if not isinstance(resolution, dict):
            raise ValueError("query_resolution 必须是对象")
        if resolution.get("status") in {"not_found", "ambiguous"}:
            result.update(status="error", message=resolution.get("message") or "平台查询对象未找到或存在多个匹配")
        elif resolution.get("status") != "matched" and not data.get("scope"):
            result["warnings"].append("查询 Skill 未返回平台对象匹配结果；空数据不能证明版本存在或没有覆盖缺口")
        if result["status"] in {"success", "partial"}:
            identity = result["query_identity"] = _query_identity(query, data, resolution)
            if identity["conflicts"]:
                detail = "、".join(f"{key} 请求 {query[key]}，返回 {identity['actual'][key]}"
                                  for key in identity["conflicts"])
                result.update(status="error", message=f"覆盖率查询对象不匹配：{detail}。已保留原始结果，未导入资产。")
            if identity["missing"]:
                result["warnings"].append("平台未返回以下查询字段，来源待核实：" + "、".join(identity["missing"]))
            if identity["aliases"]:
                result["warnings"].append("平台返回别名映射，来源待核实：" + "、".join(identity["aliases"]))
        if exit_code and result["status"] == "success":
            result.update(status="error", message=f"查询退出码 {exit_code} 与 success 状态不一致")
        # Each page preserves original stdout; the assembled asset carries query provenance.
        if result["status"] in {"success", "partial"}:
            enriched = {**data, "query_input": query, "query_identity": result["query_identity"], "warnings": result["warnings"],
                        "acquisition": {"raw_path": str(output), "exit_code": exit_code}}
            prepared = folder / "coverage.json"
            write_json(prepared, enriched)
            parsed = parse_coverage_combined(prepared)
            result["warnings"] = parsed["warnings"]
            result["selected_source"] = parsed["acquisition"].get("selected_source")
            asset = import_asset(data_root, str(prepared), "coverage",
                                 f"内网覆盖率 · {query['product']} / {query['c_version']} / {query['scope']}")
            extracted = prepare_asset_extraction(data_root, asset.asset_id)
            result["asset"] = asset_detail(data_root, asset.asset_id)["asset"]
            result["record_count"] = extracted["asset"]["structured_item_count"]
        if result["status"] == "no_data" and not result.get("message"):
            result["message"] = "查询未返回覆盖数据，请核对产品、版本和模块；不能解释为没有覆盖缺口"
    except subprocess.TimeoutExpired:
        result.update(status="error", message=f"覆盖率查询超时（{timeout:g} 秒），查询进程已结束")
    except (OSError, ValueError, TypeError) as exc:
        result.update(status="error", message=str(exc))
    write_json(folder / "result.json", result)
    return result


def _file_count(value) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _page_paths(page: dict) -> set[str]:
    """Older skills only identify files through their grouped records."""
    groups = [page.get(key) for key in ("uncovered_functions", "uncovered_lines", "uncovered_branches")]
    for key in ("uncovered", "indeterminate"):
        if isinstance(page.get(key), dict):
            groups.extend(page[key].values())
    return {path for items in groups if isinstance(items, list) for group in items
            if isinstance(group, dict) and isinstance(path := group.get("relative_path") or group.get("file_path"), str)
            and path.strip()}


def collect_pages(argv: list[str], folder: Path, timeout: float) -> tuple[dict, int]:
    """Collect one scope without combining different report snapshots."""
    deadline = time.monotonic() + timeout
    offset, limit = 0, 100
    merged = None
    fingerprint = None
    pages, issues = [], []
    seen_paths = set()
    total = None
    while True:
        page_path = folder / f"page-{offset}.json"
        with page_path.open("wb") as stdout, (folder / "query-stderr.log").open("ab") as stderr:
            process = subprocess.run(
                [*argv, "--limit", str(limit), "--offset", str(offset)],
                stdout=stdout,
                stderr=stderr,
                env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
                timeout=max(0.001, deadline - time.monotonic()),
            )
        page = json.loads(page_path.read_text(encoding="utf-8-sig"))
        if not isinstance(page, dict):
            raise ValueError("查询未返回 combined JSON 对象")
        if process.returncode or page.get("status") not in {"success", "partial"}:
            return {**page, "status": "error" if merged or process.returncode else page.get("status"),
                    "message": page.get("message") or "覆盖率分页查询未完成"}, process.returncode
        returned_scope = page.get("scope") or page.get("meta", {}).get("scope", {})
        requested_scope = (argv[argv.index("--scope") + 1] if "--scope" in argv
                           else next(item.split("=", 1)[1] for item in argv if item.startswith("--scope=")))
        if str(returned_scope.get("requested", "")).replace("\\", "/").strip("/").casefold() != requested_scope.casefold():
            raise ValueError("返回覆盖率范围与请求不一致，请核对查询 Skill")
        if returned_scope.get("recursive") is not ("--no-recursive" not in argv):
            raise ValueError("返回覆盖率递归模式与请求不一致")
        sources = page.get("snapshot", {}).get("sources", [])
        current = sorted((item.get("source", ""), item.get("coverage_timestamp", "")) for item in sources)
        current += sorted((item.get("source", ""), ",".join(sorted(item.get("metrics", []))), item.get("coverage_timestamp", ""))
                          for item in page.get("summary", {}).get("per_source", []))
        identity = (current, returned_scope.get("requested"), returned_scope.get("recursive"),
                    _platform_identity(page), page.get("summary"))
        if merged is None:
            merged = copy.deepcopy(page)
            fingerprint = identity
        else:
            if identity != fingerprint:
                raise ValueError("覆盖率报告来源、时间戳或范围已变化，请重新查询；未合并不同报告")
            page_matched_dirs = returned_scope.get("matched_dirs")
            if isinstance(page_matched_dirs, list):
                merged_scope = merged.setdefault("scope", {})
                existing_dirs = merged_scope.get("matched_dirs")
                combined_dirs = list(existing_dirs) if isinstance(existing_dirs, list) else []
                seen_dirs = set(combined_dirs)
                for item in page_matched_dirs:
                    if item not in seen_dirs:
                        seen_dirs.add(item)
                        combined_dirs.append(item)
                merged_scope["matched_dirs"] = combined_dirs
            # The parser selects the schema by presence of the nested uncovered
            # object. Never manufacture it for paginated legacy reports.
            if isinstance(merged.get("uncovered"), dict) != isinstance(page.get("uncovered"), dict):
                raise ValueError("覆盖率分页格式不一致，未合并不同格式的报告")
            for section, kinds in (("uncovered", ("functions", "lines", "branches")), ("indeterminate", ("branches",))):
                if section not in page:
                    continue
                for kind in kinds:
                    merged.setdefault(section, {}).setdefault(kind, []).extend(page.get(section, {}).get(kind, []))
            for key in ("uncovered_functions", "uncovered_lines", "uncovered_branches", "missing", "warnings"):
                merged.setdefault(key, []).extend(page.get(key, []))
            if page["status"] == "partial":
                merged["status"] = "partial"
        pagination = page.get("pagination")
        pagination = pagination if isinstance(pagination, dict) else {}
        declared = _file_count(pagination.get("total_files"))
        if total is None:
            total = declared
        elif declared is not None and total != declared:
            issues.append("各页声明的文件总数不一致")
        start = _file_count(pagination.get("offset", offset))
        count = _file_count(pagination.get("returned_files"))
        paths = _page_paths(page)
        inferred = "returned_files" not in pagination and (bool(paths) or declared == 0)
        if inferred:
            count = len(paths)
        if paths & seen_paths:
            issues.append("不同页返回了重复文件")
        seen_paths.update(paths)
        end = start + count if start is not None and count is not None else None
        pages.append({"requested_offset": offset, "offset": start, "end_exclusive": end,
                      "returned_files": count, "total_files": declared, "inferred_from_paths": inferred})
        if (start != offset or end is None or count < len(paths) or count > limit
                or (pagination.get("complete") is False and pagination.get("has_more") is False)):
            issues.append(f"偏移 {offset} 的分页范围或实收量无法核实")
        if pagination.get("has_more") is False:
            break
        continuation = pagination.get("continue_with")
        continuation = continuation if isinstance(continuation, dict) else {}
        next_offset = _file_count(continuation.get("offset"))
        limit = _file_count(continuation.get("limit", limit))
        if pagination.get("has_more") is not True or not current or not limit or next_offset is None or next_offset <= offset:
            issues.append("缺少有效分页、快照或续页位置")
            break
        if next_offset != end:
            issues.append(f"偏移 {offset} 的分页与续页 {next_offset} 不连续")
        offset = next_offset
    received = (sum(item["returned_files"] for item in pages)
                if all(item["returned_files"] is not None for item in pages) else None)
    if total is None or received != total or end != total:
        issues.append("实收文件与平台总数无法核对")
    if issues:
        merged["status"] = "partial"
        merged.setdefault("warnings", []).append("覆盖率分页未收齐或无法核实：" + "；".join(dict.fromkeys(issues)))
    merged["pagination"] = {**pagination, "offset": 0, "complete": not issues, "pages": pages,
                            "total_files": total, "returned_files": received}
    if pagination.get("has_more") is False:
        merged["pagination"]["continue_with"] = None
    return merged, 0
