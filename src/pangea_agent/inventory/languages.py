from __future__ import annotations

from pangea_agent.fs_paths import long_path, resolve_path, walk_paths

from pathlib import Path
import re
import shlex

from pangea_agent.models.analysis import AnalysisLanguage

C_CPP_SUFFIXES = {".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh"}
LUA_SUFFIXES = {".lua"}
PYTHON_SUFFIXES = {".py", ".pyw"}
SHELL_SUFFIXES = {".sh", ".bash"}
SUPPORTED_LANGUAGES = ("c_cpp", "lua", "python", "shell")
LANGUAGE_LABELS = {"c_cpp": "C/C++", "lua": "Lua", "python": "Python", "shell": "sh/Bash", "mixed": "多语言"}


def file_language(path: Path) -> str | None:
    """Identify source without importing or executing it; shebangs override script suffixes."""
    suffix = path.suffix.lower()
    if suffix in C_CPP_SUFFIXES:
        return "c_cpp"
    if suffix in LUA_SUFFIXES:
        return "lua"
    # Bound reads even for extensionless binaries and very long first lines.
    with long_path(path).open("rb") as stream:
        first = stream.readline(4096)
    if first.startswith(b"#!"):
        try:
            words = shlex.split(first[2:].decode("utf-8").strip())
        except (ValueError, UnicodeError):
            return None
        if not words:
            return None
        interpreter = Path(words[0]).name
        if interpreter == "env":
            rest = words[1:]
            while rest and (rest[0].startswith("-") or "=" in rest[0]):
                flag = rest.pop(0)
                if flag in {"-u", "--unset", "-C", "--chdir"} and rest:
                    rest.pop(0)
            interpreter = Path(rest[0]).name if rest else ""
        if interpreter in {"sh", "bash"}:
            return "shell"
        if re.fullmatch(r"python(?:[23](?:\.\d+)?)?", interpreter):
            return "python"
        # Do not mislabel zsh/fish/PowerShell as sh solely because of a .sh suffix.
        return None
    if suffix in PYTHON_SUFFIXES:
        return "python"
    if suffix in SHELL_SUFFIXES:
        return "shell"
    return None


PROTECTED_PARTS = {".git", ".pangea", ".hg", ".svn"}
IGNORED_PARTS = PROTECTED_PARTS | {"build", "dist", "third_party", "node_modules", "__pycache__", ".venv", "venv"}


def _protected(relative: Path) -> bool:
    return any(part.casefold() in PROTECTED_PARTS for part in relative.parts)


def scope_paths(root: Path, candidate: Path, excluded: dict | None = None):
    """User-selected ancestry overrides discovery defaults, never repository boundaries."""
    def skip(reason):
        if excluded is not None:
            excluded[reason] = excluded.get(reason, 0) + 1

    def checked(path):
        resolved = resolve_path(path)
        _ensure_inside_repository(resolved, resolved_root)
        if _protected(path.relative_to(root)) or _protected(resolved.relative_to(resolved_root)):
            skip("protected")
            return False
        return True

    def unreadable(error):
        raise error

    resolved_root = resolve_path(root)
    if not checked(candidate) or not long_path(candidate).exists():
        return
    if long_path(candidate).is_file():
        yield candidate
        return
    for directory, children, names in walk_paths(candidate, onerror=unreadable):
        parent = Path(directory)
        for name in list(children):
            child = parent / name
            if name in IGNORED_PARTS or name.casefold() in PROTECTED_PARTS:
                skip("protected" if name.casefold() in PROTECTED_PARTS else "ignored:" + name)
                children.remove(name)
            elif not checked(child) or long_path(child).is_symlink():
                if long_path(child).is_symlink():
                    skip("link")
                children.remove(name)
        for name in names:
            path = parent / name
            if checked(path) and long_path(path).is_file():
                yield path


def source_files(repositories: list[dict], scopes: list[str], *, scope_details=None):
    """Yield unique in-bound source files, retaining repository identity."""
    seen = {}
    for repository in repositories:
        root = resolve_path(Path(repository["source_root"]))
        for scope in scopes or ["."]:
            candidate = root / _normalize(scope)
            detail = {"directory": scope, "matched_file_count": 0, "excluded": {}}
            if scope_details is not None:
                scope_details.append(detail)
            for path in scope_paths(root, candidate, detail["excluded"]):
                key = (repository["repo_id"], path.relative_to(root).as_posix())
                fresh = key not in seen
                if fresh:
                    seen[key] = file_language(path)
                language = seen[key]
                if not language:
                    counts = detail["excluded"]
                    counts["unsupported"] = counts.get("unsupported", 0) + 1
                    continue
                detail["matched_file_count"] += 1
                if fresh:
                    yield repository, path, language


def detect_analysis_languages(repositories: list[dict], requested_scopes: list[str]) -> list[str]:
    found = {language for _, _, language in source_files(repositories, requested_scopes)}
    if not found:
        raise ValueError("用户指定范围没有可分析的 C/C++、Lua、Python 或 sh/Bash 源码")
    return sorted(found)


def language_mode(languages: list[str]) -> str:
    return languages[0] if len(languages) == 1 else "mixed"


def detect_analysis_language(
    repositories: list[dict], requested_scopes: list[str]
) -> AnalysisLanguage:
    return language_mode(detect_analysis_languages(repositories, requested_scopes))


def _normalize(value: str) -> str:
    return value.replace("\\", "/").strip("/") or "."


def _ensure_inside_repository(path: Path, root: Path) -> None:
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"源码范围越过仓库边界：{path}") from exc
