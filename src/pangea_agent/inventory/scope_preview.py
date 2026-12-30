"""Read-only projection of the exact explicit source selection used by source-first."""
from __future__ import annotations

from pangea_agent.fs_paths import long_path, resolve_path

import hashlib
import json
from pathlib import Path

from .languages import C_CPP_SUFFIXES, LUA_SUFFIXES, IGNORED_PARTS, PROTECTED_PARTS, source_files, language_mode, PYTHON_SUFFIXES, SHELL_SUFFIXES
from pangea_agent.repositories.resolver import resolve_repositories_from_contract

RULES_REVISION = hashlib.sha256(json.dumps({
    "selection": "explicit-directories-v2", "protected": sorted(PROTECTED_PARTS),
    "policy": "on-demand-v1", "c_cpp": sorted(C_CPP_SUFFIXES),
    "lua": sorted(LUA_SUFFIXES), "python": sorted(PYTHON_SUFFIXES),
    "shell": sorted(SHELL_SUFFIXES), "shebang": "sh-bash-python-v1", "ignored": sorted(IGNORED_PARTS),
}, sort_keys=True).encode()).hexdigest()


def scope_revision(repository: str, scopes: list[str], paths: list[str]) -> str:
    value = {"repository": repository, "source_scope": scopes,
             "rules_revision": RULES_REVISION, "files": sorted(set(paths))}
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def preview_scope(data_root: str, repository: str, source_scope: list[str], *, require_directories: bool = True) -> dict:
    if require_directories:
        from .selected_directories import validate_selected_directories
        validate_selected_directories(data_root, repository, source_scope)
    if not isinstance(source_scope, list) or not source_scope:
        raise ValueError("请选择真实存在的非根下级目录")
    if any(not isinstance(item, str) or not item.strip() or "\0" in item for item in source_scope):
        raise ValueError("源码范围必须是非空相对路径")
    scopes = sorted(set(item.strip().replace("\\", "/") for item in source_scope))
    repositories = resolve_repositories_from_contract({"repository": repository}, data_root)
    roots = {repo["repo_id"]: resolve_path(Path(repo["source_root"])) for repo in repositories}
    for root in roots.values():
        for scope in scopes:
            candidate = resolve_path(root / scope)
            candidate.relative_to(root)
            if not long_path(candidate).exists():
                raise ValueError(f"源码范围不存在：{scope}")
    details = []
    files = []
    for repo, file, language in source_files(repositories, scopes, scope_details=details):
        # Validate accessibility now; never turn a read fault into zero hits.
        with long_path(file).open("rb") as source:
            source.read(1)
        relative = file.relative_to(roots[repo["repo_id"]]).as_posix()
        files.append({"relative_path": relative, "size_bytes": long_path(file).stat().st_size, "language": language})
    files.sort(key=lambda item: item["relative_path"])
    languages = sorted({item["language"] for item in files})
    return {"preview_state": "complete", "normalized_scope": scopes,
            **({"analysis_language": language_mode(languages), "analysis_languages": languages} if languages else {}),
            "matched_file_count": len(files), "files": files, "scope_details": details,
            "rules_revision": RULES_REVISION,
            "scope_revision": scope_revision(repository, scopes, [item["relative_path"] for item in files])}


def assert_scope_revision(contract: dict, data_root: str) -> None:
    expected = contract.get("expected_scope_revision")
    if expected:
        current = preview_scope(data_root, contract["repository"], contract["source_scope"], require_directories=False)
        if current["scope_revision"] != expected:
            raise ValueError("SOURCE_SCOPE_CHANGED: 源码文件集合已变化，请重新预览并确认范围")
