# 风险全局底图构建与四轨派单（risk-method-v2 · Stage 1）

仅适用于 `analysis_scene.method_version=risk-method-v2`。本阶段不按文件机械切块、不提前下风险结论；职责是提取历史故障代码特征、构建全局四轨底图，并按**四大正交专项轨道**派发 Stage 2 任务。

## 一、输入阅读与历史故障特征提取（DTS + MR Diff + 缺陷资产）

1. 先读 `analysis_scene`、`planning_metadata` 中的 `risk_topology_overview`（已按运行态 `phase_hint="runtime"`、高危未清理出口 `uncleaned_exit_slices` 与全局分配优先排序，`init_or_boot` 排在末位）与 `risk_topology_summary`（C/C++ 与 Lua 四轨结构索引；Python/Shell 直接读源码）。
2. 再读 `dts_context`（冻结历史故障库、`homologous_dts`、`requested_dts_ids`、`requested_mr_urls`），并核对 `asset_candidates` 与 `methodology_catalog`：
   - **MCP 精准取证（绝不按模块盲搜）**：`requested_dts_ids` 或 `requested_mr_urls` 非空时：① 若会话挂载读单或差异查询服务（默认 `DTS-mcp`/`codehub-mcp`，以本次宿主映射为准），逐单读取详情、MR 链接与真实 Diff；② 提炼四要素：**`buggy_skeleton`（以“[数据/状态] 到达 [危险操作] 时缺少 [必需保护]”凝练不变量破坏根因）**、**`fixed_guard`**、**`already_fixed_check`（老单已修复免疫判据）**，以及**同源变种四轴线索（① 语义同族/兄弟命令/对称清理接口；② 布尔条件反转或返回约定背离；③ `0`/`NULL`/负转无符号边界；④ 命名/注释与实现语义背离）**；③ 存为全局 `kind=note`（`relates_to=[]`）并在派单时点名唯一负责轨；④ 未挂载 MCP 或拉取失败时**严禁编造 Diff**，改消费 `dts_context.homologous_dts`/`matched_patterns` 并写 `kind=unresolved` 注明原因。
   - **资产与方法论挂接**：将已选 `asset_candidates` 的 `candidate_id` 填入对应单元 `asset_item_ids`，匹配的 `methodology_catalog` 真实 ID 填入 `methodology_ids`。

## 二、构建全局四轨底图（`kind=note`，`format_version=risk-blueprint-v1`）

保存一条 `kind=note`、`relates_to=[]` 的全局底图对象。**运行态主战场铁律**：当范围含运行期源码（建连/会话、收发包与 IO、管理命令、升级校验、超时断链恢复）时，**至少 80% 实体聚焦 `phase_hint="runtime"` 及 `uncleaned_exit_candidates`/`global_alloc_candidates`**，严禁启动期一次性池表初始化占满底图：
- `resource_entities`：跨函数/跨文件受管资源（会话/升级上下文、堆缓冲、fd/socket、句柄、引用计数、定时器、队列/DMA/mempool 额度）、并发/建连/恢复路径惰性初始化或覆写的全局/静态指针（对照 `global_alloc_candidates`，勿因小缓冲如 4KB 遗漏）、以及多出口分配校验函数族；写明获取点、所有权流转（含 callee 失败是否消费入参）与释放点（供 `resource_lifecycle` 查 L1–L10）。
- `concurrency_contexts`：独立执行流（主线程、并发工作线程、中断/软中断/信号、定时器/异步回调、Skynet/OpenResty 协程、IPC 对端进程）、单函数并发重入共享态、弱内存序 publish/consume 标志对及预期保护（供 `concurrency_timing` 与 `resource_lifecycle`）。
- `transaction_chains`：多步状态修改、耦合元数据更新（计数/bitmap/checksum/dirty flag）、资源分配或跨边界调用的核心事务入口链（供 `error_rollback`）。
- `memory_hazard_zones`：跨线程/跨进程共享指针、销毁与回调/定时器/DMA 注销排空交错点、池/Ring/SHM 复用槽位与 Double-Fetch 读取区、`realloc` 别名热点、非常量长度/变长结构体写边界、非清零堆缓冲部分写入后跨函数按字符串/结构消费的数据契约点（供 `memory_corruption`）。
- `state_invariants`（可选，状态机/长生命周期结构体密集模块建议填写）：核心结构体跨 `init`/`reset`/`refill`/`error`/`free` 须保持的字段不变量及全部写者（四轨共享核对）。

```json
{
  "format_version": "risk-blueprint-v1",
  "resource_entities": [{"id": "RES-001", "name": "auth_ctx", "acquire_sites": ["repo:src/auth.c:45"], "release_sites": ["repo:src/sess.c:142"], "ownership_notes": "挂接 sess->auth_ctx；失败由 caller 释放"}],
  "concurrency_contexts": [{"id": "CTX-001", "name": "控制线程 vs 状态机线程", "shared_state": ["sess->state", "g_conn_cnt"], "expected_guard": "sess_lock"}],
  "transaction_chains": [{"id": "TXN-001", "name": "会话初始化与异步认证", "entry": "repo:src/sess.c:20", "side_effect_steps": ["分配 auth_ctx", "更新 sess->cnt", "注册回调", "启定时器"]}],
  "memory_hazard_zones": [{"id": "MEM-001", "name": "auth_ctx 跨线程销毁与晚到回调悬空写", "release_or_reuse_sites": ["repo:src/sess.c:142"], "concurrent_access_sites": ["repo:src/auth.c:88"], "hazard_notes": "释放后池槽位立即可复用，晚到回调写踩新连接"}],
  "state_invariants": [{"id": "INV-001", "name": "sess->buf 非空 <=> buf_len > 0 且 state != CLOSED", "writers": ["repo:src/sess.c:48", "repo:src/sess.c:142"]}]
}
```

## 三、按四大正交专项轨道派发单元（`plan-write` / `plan-write-batch`）

- 废除按文件机械互斥切块。正常规模按 **4 个专职轨道**派单并填 `risk_track`（**不同轨道允许且应共享核心 `owned_files`**，同轨内拆子单元须互不重叠）：
  1. `error_rollback`：异常分支、耦合元数据回滚与错误码传播（覆盖 `transaction_chains`/`state_invariants`；**默认兼任主干流程 owner 与跨轨 DTS 兜底认领轨**）。
  2. `concurrency_timing`：锁纪律、弱内存序与存活态并发竞态（覆盖 `concurrency_contexts`；多并发域时按域拆互不重叠子单元）。
  3. `resource_lifecycle`：L1–L10 泄漏、并发全局惰性初始化覆写、跨阶段孤儿与重复释放（对照 `uncleaned_exit_slices`/`alloc_flow_slices`/`global_lazy_or_alloc_writes`，**覆盖全部含分配/资源获取的目标文件**）。
  4. `memory_corruption`：跨线程/跨进程/DMA 释放后访问踩内存、Double-Fetch、`realloc` 别名、类型混淆与空间越界写（覆盖 `memory_hazard_zones` **及全部含 `memory_anchors`（`raw_memory_op`/`string_consume`）的目标文件**，与资源轨“覆盖全部含分配/资源获取的目标文件”对称；同一文件被资源轨持有不构成内存轨跳过的理由）。
- **四轨完备红线**：对 C/C++，**严禁因 `target`/`focus` 只提“内存泄漏”就跳过 `memory_corruption` 或其他轨道**；除非用户显式指定单轨或目标无指针/缓冲/并发共享态，四轨必齐派。
- **启动目录隔离与防注意力饱和拆单（硬约束）**：范围同时含 `init_or_boot`（`init/`、`*_init.c`）与 `runtime` 业务文件时，`resource_lifecycle`（及大范围 `concurrency_timing`/`memory_corruption`）**严禁将 `init/` 与运行期文件混塞同单**；须按运行期业务契约闭包拆为独立高优细单（控制单单元源码规模，防超长文件族致 Worker 注意力饱和漏看冷门错误出口），`init/` 单独隔离为尾单。
- **单主干画图与 DTS 点名认领**：仅指定 **1 个主干单元**（默认 `error_rollback`）在 `purpose` 交付模块流程（`kind=flow`，含节点、连线与路径），其余轨注明免重复画图。每条导入的 DTS/MR/资产特征须在对应轨 `purpose` **显式写出单号/ID 归属**（泄漏→`resource_lifecycle`，踩内存/空指针/越界/未初始化/缺终止符/长度语义错位→`memory_corruption`，并发/锁/内存序→`concurrency_timing`，跨轨兜底→`error_rollback`）。
- 每轨单元的 `owned_files`/`context_files` 须同时纳入“创建/加锁/写入”与“销毁/注销/跨流回调”两侧（只读参考放 `context_files`），严禁只看半边契约；确无某轨物理对象时方可跳过并在 `summary` 说明依据。
