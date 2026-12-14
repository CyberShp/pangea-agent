"""Freeze the explicit selected-repository read boundary, separately from ownership."""
from __future__ import annotations

from pangea_agent.fs_paths import long_path, resolve_path

import hashlib
from pathlib import Path, PurePosixPath

from pangea_agent.agent_io import read_json, write_json
from pangea_agent.graph.workflow_store import run_directory
from pangea_agent.repositories.resolver import resolve_repositories_from_contract

POLICY = "repository-local-v1"
RELATED_INSTRUCTIONS = (
    "primary_repository 是唯一主分析仓；related_repositories 是本次可按需追查的关联源码仓，"
    "不承担规划、覆盖率或修改责任。遇到共享对象、消息、注册回调或异步任务时，以真实标识为线索，"
    "用 source-search 省略 repo_id 和 path 跨已选仓搜索，或按关联仓单独定位。"
    "核对另一侧的对象身份、持有期限、排空或副本保护，不能仅凭同名推断关联。"
    "在主仓单元中引用各自 repo_id:path:line 的依据，缺失一侧或未扫完就说明缺口。"
)
INSTRUCTIONS = (
    "本策略优先于既有rubric中的冻结目录读取限制；不改变主责、结果归属或审核策略。"
    "起始范围用于确定分析目标和单元主责；可通过绑定源码工具直接追查本次选中代码仓内的调用者、"
    "被调用者、类型和配置，不申请逐文件扩展。allowed_paths/owned_regions仍描述原始主责或上下文，"
    "不代表此策略下的全部可调查文件。补充调查文件只用于相关理解和证据，不自动扩大规划、覆盖义务或"
    "产生新分析单元。不得枚举全仓代替围绕目标调查；仓外实现如实标注未调查，不猜造。"
    "分析期间按静态代码处理，工具补存后引用保存的代码，不刷新版本。搜索有过滤、截断或失败时，"
    "无命中只代表本次搜索结果，不证明整个项目不存在。当前流程不启用Reviewer。"
)


def _inside(root: Path, path: Path) -> Path:
    resolved = resolve_path(path)
    if not resolved.is_relative_to(resolve_path(root)):
        raise ValueError(f"源码调查路径越过边界：{path}")
    return resolved


def freeze_investigation(state: dict, repositories: list[dict], incremental: dict | None) -> None:
    contract = state["task_contract"]
    if contract.get("source_investigation_policy") != POLICY:
        return
    run = resolve_path(run_directory(state))
    primary = contract.get("repositories") or [contract["repository"]]
    related = contract.get("related_repositories") or []
    selected = set(primary + related)
    parent = None
    if incremental:
        # Derivation preserves its parent's explicit policy; it never silently
        # grants a historical run broader access because the program was updated.
        parent_contract = read_json(incremental["root"] / "parent-contract.json")
        if parent_contract.get("source_investigation_policy") != POLICY:
            raise ValueError("增量分析必须沿用父 Run 的源码调查策略")
        if incremental["request"]["mode"] == "supplement":
            from pangea_agent.documents.incremental import _run
            parent = _run(state["data_root"], incremental["request"]["parent_run_id"])
            source = read_json(_inside(parent, parent / "inputs/source-investigation.json"))
            if source.get("policy") != POLICY:
                raise ValueError("父 Run 源码调查策略缺失或损坏")
            roots = source["repositories"]
    # A test-tool selection alone never grants a repository-wide search.
    # Related roots live only here, outside the inventory and ownership manifest.
    if parent is None:
        roots = [r for r in repositories if r["repo_id"] in primary]
        if related:
            roots.extend(resolve_repositories_from_contract({"repositories": related}, state["data_root"]))
    if {r["repo_id"] for r in roots} != selected:
        raise ValueError("源码调查根与本次选中代码仓不一致")
    entries = []
    for item in roots:
        # Preserve inherited paths verbatim. Resolving them again here could
        # silently follow a repository that has since been redirected.
        root = item["source_root"]
        entry = {"repo_id": item["repo_id"], "source_root": root if parent else str(resolve_path(Path(root)))}
        if item["repo_id"] in related:
            entry["git"] = item["git"]
        entries.append(entry)
    payload = {"policy": POLICY, "repositories": entries}
    if related:
        payload.update(primary_repository=contract["repository"], related_repositories=related)
    write_json(run / "inputs/source-investigation.json", payload)
    if parent is not None:
        _inherit_supplemental(parent, run, selected)


def _inherit_supplemental(parent: Path, run: Path, selected: set[str]) -> None:
    manifest_path = _inside(parent, parent / "inputs/source-supplemental.json")
    if not long_path(manifest_path).is_file():
        return
    manifest = read_json(manifest_path)
    if manifest.get("format_version") != "pangea-source-supplemental-v1":
        raise ValueError("父 Run 补充源码清单格式不受支持")
    files = []
    for item in manifest.get("files", []):
        repo, relative = item["repo_id"], item["path"]
        parsed = PurePosixPath(relative.replace("\\", "/"))
        if repo not in selected or not relative or parsed.is_absolute() or ".." in parsed.parts or ":" in relative:
            raise ValueError("父 Run 补充源码路径越过仓库边界")
        source_root = _inside(parent, parent / "inputs/source" / repo)
        source = _inside(source_root, source_root / str(parsed))
        target_root = _inside(run, run / "inputs/source" / repo)
        target = _inside(target_root, target_root / str(parsed))
        # Validate precisely the bytes being inherited, not a second read of
        # the parent path after validation. Never attach a manifest to differing
        # bytes already frozen in the child Run.
        content = long_path(source).read_bytes()
        if (type(item.get("bytes")) is not int or item["bytes"] != len(content)
                or item.get("sha256") != hashlib.sha256(content).hexdigest()):
            raise ValueError(f"父 Run 补充源码完整性校验失败：{repo}/{relative}")
        if long_path(target).exists():
            if long_path(target).read_bytes() != content:
                raise ValueError(f"子 Run 已保存源码与继承证据不一致：{repo}/{relative}")
        else:
            from .repository_source import atomic_bytes
            atomic_bytes(target, content)
        files.append({**item, "inherited_from_run": parent.name})
    write_json(run / "inputs/source-supplemental.json", {**manifest, "files": files})


def attach_investigation(run: Path, task: dict) -> None:
    path = run / "inputs/source-investigation.json"
    # Read the frozen contract as authority, not the mere existence of a file.
    contract = read_json(run / "inputs/task-contract.json")
    if contract.get("source_investigation_policy") != POLICY:
        return
    payload = read_json(path)
    if payload.get("policy") != POLICY:
        raise ValueError("源码调查策略缺失或损坏")
    task["source_investigation_policy"] = POLICY
    task["source_investigation_instructions"] = INSTRUCTIONS
    if contract.get("related_repositories"):
        task["primary_repository"] = contract["repository"]
        task["related_repositories"] = contract["related_repositories"]
        task["source_investigation_instructions"] += RELATED_INSTRUCTIONS
    task.setdefault("inputs", []).append({
        "input_id": "source_investigation", "path": str(path),
        "label": "本次选中仓库的调查范围；主责仍由起始范围及单元决定",
    })
