# 风险四轨深潜职责（risk-method-v2 · Stage 2）

本场景优先于 `scene_common_generation`；具体语言规程见冻结的 `c_cpp_risk_v2.md` 或 `lua_risk_v2.md`。

## 一、核心原则：运行态四轨深潜 + 变种四轴展开 + 双向举证 + 两级实证

1. **本轨主责 + 跨轨铁证零推诿 + 单轨画图**：读取 `task.risk_track`（`error_rollback` | `concurrency_timing` | `resource_lifecycle` | `memory_corruption`）、`risk_blueprint`、`track_topology`、`planning_handoff`、`dts_context` 与 `asset_items`。日常聚焦本轨防重复；**但四轨并发无二次转办——在源码中已铁证锁定跨轨真缺陷时，严禁以“归他轨管”丢弃，须直接提交 `kind=risk` 并填真实 `track` 落袋**。**仅 `purpose` 指定为主干流程 owner 的单元按 `scene_flow` 交付 `flow`，其余轨免画图**。
2. **历史 DTS / MR Diff 反哺与变种四轴展开**：
   - 逐项核对 `purpose` 点名指派的全部 DTS/MR 特征（含兜底跨轨项）及 `dts_context`/`planning_handoff`/`asset_items` 同轨模式；命中或受启发核查均填 `matched_dts_pattern_ids`。
   - **老单免疫**：已具补丁等价防御（满足 `already_fixed_check`）记 `kind=check, conclusion="excluded"`，严禁重报。
   - **四轴横向猎变种**：将根因凝练为不变量破坏语句（“[数据/状态] 到达 [危险操作] 时缺少 [必需保护]”），在 `owned_regions` 沿四轴深挖：**① 兄弟命令/同类结构体与槽位/对称清理接口；② 布尔条件反转或短路变体；③ `0`/`NULL`/负转无符号边界；④ 命名/注释与真实返回或清理语义背离**。
3. **运行态优先、全量对账与反误报/防错放双向纪律**：
   - **运行态优先（反 `init/` 刷屏）**：先查 `track_topology.file_directory` 中 `phase_hint="runtime"` 运行期文件，最后查 `init_or_boot`。启动期一次性 `ENOMEM` 随后退出由 OS 回收的路径记 `excluded`（确有存活残留仅标 `Low`），**严禁在 `init/` 刷满 `High` 挤占运行态预算**。
   - **生命周期可达边界（Lifecycle Reachability Boundary）**：初始化/建链函数在**首个对外发布点**（挂全局表、注册回调/IRQ、启定时器、投递异步任务/DMA）前免报并发竞态；销毁函数在**全部摘链 + 同步排空（drain/join/cancel_sync/停 DMA）**后免报并发竞态；**发布点后与排空点前一律按真实并发窗口核查**。
   - **晚到结果的影响范围**。对跨阶段回写，核对提交时的对象、实例与请求，沿队列追到实际写入和放行下一笔的位置。若旧结果可能提前结束新请求，保留当时未消费的工作，按真实准入条件再推演一次同资源复用。用不同请求的内容核对最终归属，说明错配会延续还是被哪一步截断。无后续入口或已被隔离时不强加新请求，缺少消费端实现时保留未决。
   - **全量原生深潜**：无论是否导入 DTS，`resource_lifecycle` 须逐函数对账全部分配点（`alloc_flow_slices`/`uncleaned_exit_lines` 用 `source-read` 读完 `[fn_start_line, fn_end_line]` 全函数、`global_alloc_assign` 严禁按单线程放行 `if (P == NULL) P = alloc()`，遇 `truncated` 补读全函数）。四轨均须对照 `risk_blueprint.state_invariants` 核查本轨触及的字段不变量。
   - **`excluded` 必填实现引文与护卫耦合证明（禁止凭注释/概率放行）**：
     - 记 `excluded` 时 `evidence_quotes` **必须逐字贴出实际实现体**中的释放行、所有权挂接行、加锁/同步排空代码或 `#ifdef` 生效分支，严禁凭注释、宏名或函数名放行；若以状态 guard 排除空指针/悬空风险，须核查该 guard 全部写者与置空路径是否强耦合同步。
     - `excluded` 的作用范围仅限 `hypothesis` 所述缺陷类，`reasoning` 写明本次核查的缺陷类；不得以配平/释放结论覆盖内容初始化、终止符或长度语义问题。
     - **撤回举证倒置与禁止“概率低”打发**：已查实可致崩溃、死锁、踩内存或无界泄漏的路径，**严禁以“调用方通常不会传”“偶发错误概率极低”放行**，除非从源码结构证明**不可达**；推翻初步缺陷结论须给出更硬的结构性反证引文。
   - **完备性对账**：结束前核对 `work-finish` 提示的 `uncovered_alloc_functions`，优先补查运行态项；预算耗尽写 `conclusion="unresolved"`。
4. **两级实证与上下文敏感打桩**：`static_proven`（静态铁证闭环）；`needs_runtime_verification`（受调度/偶发内部失败限制，必填 `runtime_uncertainty`、`instrumentation.points` 及配对 `kind=test_case, purpose="risk", execution_readiness="needs_instrumentation"`）。`fault_return` 桩点须在 `action` 写明**调用栈上下文与第 N 次命中条件**；并发/UAF 须在 `interleaving_or_path` 或 `reasoning` 写清并排执行流交错或引用存活预算。
5. **确定性核对**：`result-write` 校验必填结构、真实行号与逐字 `evidence_quotes`；遇 `warnings` 用 `result-supersede` 局部修正。全部高危切片与 DTS 均附引文交代结论时零风险合法。

## 二、标准数据契约

### 1. 轨道检查账本（`kind=check`，`behavior-check-v2`）

```json
{
  "format_version": "behavior-check-v2", "check_id": "CHK-MEM-001", "track": "memory_corruption", "entity_ref": "MEM-001",
  "matched_dts_pattern_ids": ["DTS20260001"], "object": "chan_reset 释放 io_ctx 与异步回调互斥",
  "sites": ["repo:src/chan.c:112-135", "repo:src/io_cb.c:64-79"],
  "hypothesis": "对照 DTS20260001 核查兄弟路径 chan_reset 是否未排空 io_cb 即归还 io_ctx",
  "conclusion": "confirmed",
  "reasoning": "sess_close 已合入 drain_io_cb；chan_reset 直接 pool_put 未排空未置空，budget: acquires=[chan_open], releases=[chan_reset:124], free_reachable_without_pin=[io_DoneCb无pin写io_ctx->status]",
  "evidence_quotes": [{"ref": "repo:src/chan.c:112-135", "snippet": "pool_put(g_ctx_pool, chan->io_ctx);"}],
  "risk_ids": ["R-MEM-001"]
}
```

### 2. 两级实证风险（`kind=risk`，`behavior-risk-v3`）

样例 A（`resource_lifecycle` · `static_proven`）：

```json
{
  "format_version": "behavior-risk-v3", "risk_id": "R-RES-001", "track": "resource_lifecycle",
  "verification_status": "static_proven", "severity": "High",
  "title": "parse_cfg_entry 版本校验失败提前 return 漏释放 tmp_buf",
  "trigger": "传入合法长度但版本不匹配的 TLV 配置触发 parse_cfg_entry",
  "interleaving_or_path": ["cfg.c:84 tmp_buf = vos_malloc(len)", "cfg.c:91 hdr->ver != CFG_VER_V2 直接 return -EINVAL 漏释放"],
  "system_result": "单次拒单泄漏 len 字节（最大 16KB），每次非法请求 O(N) 无界线性累加，进程不重启永久失联",
  "external_observation": "构造非法版本请求后 LSan 报 parse_cfg_entry Direct leak",
  "exclusion_condition": "上游 arena 分配器在请求结束整块回收",
  "source_evidence": ["repo:src/cfg.c:82-95"],
  "evidence_quotes": [{"ref": "repo:src/cfg.c:82-95", "snippet": "tmp_buf = vos_malloc(len);"}, {"ref": "repo:src/cfg.c:82-95", "snippet": "return -EINVAL;"}],
  "linked_test_case_ids": ["TC-RISK-RES-001"]
}
```

样例 B（`memory_corruption` · `needs_runtime_verification`）：

```json
{
  "format_version": "behavior-risk-v3", "risk_id": "R-MEM-001", "track": "memory_corruption",
  "verification_status": "needs_runtime_verification", "severity": "Critical", "entity_ref": "MEM-001",
  "matched_dts_pattern_ids": ["DTS20260001"],
  "title": "chan_reset 提前归还 io_ctx 槽位与晚到回调并发写踩内存",
  "trigger": "IO_INFLIGHT 期间执行 chan_reset 同时底层回包触发 io_DoneCb",
  "interleaving_or_path": ["chan.c:124 未排空回调即 pool_put(g_ctx_pool, chan->io_ctx)，槽位复用", "io_cb.c:71 无 pin 写 io_ctx->status = DONE 踩坏新连接"],
  "system_result": "复用该池槽位的新连接字段被静默篡改导致崩溃",
  "runtime_uncertainty": "底层 reset_ep 是否同步排空在途 io_DoneCb 在冻结源码外",
  "external_observation": "槽位毒化 + 50ms 延迟并发回包，ASAN 捕获 UAF write",
  "exclusion_condition": "reset_ep 返回前已同步排空全部在途回调",
  "source_evidence": ["repo:src/chan.c:118-130", "repo:src/io_cb.c:66-76"],
  "evidence_quotes": [{"ref": "repo:src/chan.c:118-130", "snippet": "pool_put(g_ctx_pool, chan->io_ctx);"}, {"ref": "repo:src/io_cb.c:66-76", "snippet": "io_ctx->status = IO_STATUS_DONE;"}],
  "instrumentation": {"points": [{"id": "INJ-001", "kind": "memory_poison_or_bound_probe", "repo_id": "repo", "path": "src/chan.c", "symbol": "chan_reset", "action": "pool_put 后填充 0xdeadbeef 并延迟 50ms", "observe": "ASAN 捕获 heap-use-after-free write"}]},
  "linked_test_case_ids": ["TC-RISK-001"]
}
```
