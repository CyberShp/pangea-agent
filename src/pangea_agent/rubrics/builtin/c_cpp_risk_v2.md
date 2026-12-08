# C/C++ 四轨深潜检查规程（risk-method-v2）

配合 `scene_risk_v2.md` 使用，严格遵守 C/C++ 真实求值语义（短路求值、整数提升/无符号回绕、宏展开副作用、Release 下 `assert` 消失，以及**UB 被编译器武器化**：先解引用后判空被优化删去、有符号溢出检查 `if (a + b < a)` 被消除、敏感缓冲 `memset` 被死存储消除）。四轨主责正交；已查实源码铁证的跨轨真缺陷须按真实 `track` 直接建账，严禁推诿丢弃。

## 轨道一：异常分支与状态回滚（`error_rollback`）

锚点：`track_topology.error_slices`、`risk_blueprint.transaction_chains`、`state_invariants`（主责状态/耦合元数据/锁回滚、错误传播及兜底跨轨缺陷；事务失败中已铁证锁定的漏释放/悬空访问按对应 `track` 直接建账）：
1. **副作用与耦合元数据逆序回滚**：产生副作用（回调/定时器注册、加锁、状态字段写、**耦合元数据**如计数/bitmap/checksum/shadow copy/dirty flag）后的每条 `return`/`goto`/`break`，逐项核对前置变更是否逆序完整撤销（防半提交）；核查 `realloc`/缓存驱逐/树分裂后外层内部指针与迭代器是否刷新。
2. **错误码吞没、双通道不一致与无符号截断**：核查清理期 `close()`/日志/回滚调用是否覆写原失败码 `rc` 或静默映射为成功；核查返回值与 `*errp`/出参双通道一致（返回失败未设错，或设错后返回成功继续用半初始化态）；核查 `read`/`write`/`recv`/`send`/`snprintf` 负返回赋给 `size_t` 变 `SIZE_MAX` 致 `if (n < 0)` 永假；核查错误分支调日志覆写 `errno`，及有合法哨兵值的 API（`strtol`/`getpwnam`）调用前未清 `errno = 0`。
3. **系统调用 `EINTR` 与部分读写**：阻塞 syscall 缺 `EINTR` 重试、partial read/write 重试未推进偏移、以及**严禁对 `close()` 做 `EINTR` 重试**（Linux 下 fd 已释放，重试会误关并发新 fd）。
4. **跨调用脏态与不变量破损**：核查失败残留的 `static` 标志、缓存、状态机字段、半填充输出缓冲或破损 `state_invariants` 是否污染下次正常调用/重试。
5. **打桩配方**：偶发内部失败标 `needs_runtime_verification`，配 `kind="fault_return"` 并在 `action` 写明**调用栈上下文与第 N 次命中条件**。

## 轨道二：锁纪律与存活态并发竞态（`concurrency_timing`）

锚点：`track_topology.concurrency_anchors`（含 `global_lazy_init_or_alloc`）、`shared_access_matrix`、`risk_blueprint.concurrency_contexts`（主责存活对象与共享全局态竞态；销毁后踩内存归轨道四；发布点前与同步排空后按 `scene_risk_v2` 边界免报）：
1. **锁集交集、显式时间线与单函数重入 TOCTOU**：对共享变量 `V` 枚举全部路径核对锁集交集，**上报必写明两条具体执行流的并排交错时间线**（严禁空泛断言或以“只是 flag”免锁）。对照 `shared_access_matrix`（含 `scope="global_or_static"` 单函数写者）与 `global_lazy_init_or_alloc`，核查多线程并发重入同一函数时的无锁读-改-写与 TOCTOU；致读端见半初始化态或错乱在本轨上报，纯覆写全局指针泄漏由轨道三（L7）主责（轨道三未覆盖对应文件时直接以 `track="resource_lifecycle"` 落袋）。
2. **弱内存序与 Publish/Consume 屏障配对（ARM64/RISC-V）**：写端填完结构体字段后写指针/就绪标志、读端判标志后再读字段，核查是否成对使用 release/acquire 原子操作或 `smp_wmb`/`smp_rmb`；单边缺屏障可致读端观测半初始化对象。
3. **锁纪律、上下文兼容、死锁与等待丢失**：核对 `lock_held_calls`（持锁阻塞 I/O、回调、加第二把锁）、AB-BA 锁序反转与异常漏解锁；核查自旋锁/中断/定时器回调内调休眠锁或阻塞分配（`GFP_KERNEL`/`mutex_lock`），及进程态与中断/软中断共享仅用普通 `spin_lock`；核查**同步取消持锁死锁**（持 `obj->lock` 调 `timer_delete_sync`/`cancel_work_sync`/`pthread_join` 而回调亦取 `obj->lock`）；核查放锁等待（`cond_wait`/sleep）重获锁后未重读共享态、错误/关闭路径漏广播唤醒无限等待者（Stranded Waiters）、以及误用 `timer_pending()`/`work_is_pending()` 瞬时快照作同步。
4. **信号重入与多线程 `fork()` 锁死**：signal handler 内调非 async-signal-safe 函数（`malloc`/`free`/`printf`/锁）或未保恢复 `errno`；多线程 `fork()` 后子进程未 `exec` 前调依赖已锁全局锁的库函数死锁。
5. **打桩配方**：窄窗竞态标 `needs_runtime_verification`，配 `kind="race_window_delay"` 及 TSAN/不变量判据。

## 轨道三：资源配平与内存/句柄泄漏、重复释放（`resource_lifecycle`）

先看 `track_topology.file_directory`（**优先 `phase_hint="runtime"`，最后 `init_or_boot`**），锚点：`alloc_flow_slices`（重点 `uncleaned_exit_lines`）、`resource_anchors`（重点 `global_alloc_assign`）、`error_slices`、`risk_blueprint.resource_entities`（主责运行态全路径泄漏与重复释放；释放后悬空访问归轨道四）。**`excluded` 仅表示本条 check 的 `hypothesis`（配平/泄漏）已排除，不代表函数无缺陷；通读全函数时若看到“非清零申请 + 部分写入 + 传出后按字符串消费”，须按跨轨铁证直接以 `track="memory_corruption"` 建账，证据不足记 `unresolved`，严禁并入配平结论。**逐函数通读源码核对 **L1–L10 靶标**：
1. **L1 早退/校验后置/`goto` 阶梯错位**：紧盯 `uncleaned_exit_lines`，**`source-read` 一次读完 `[fn_start_line, fn_end_line]` 全函数**，核对全部 `return`/`goto`/`break`/`continue` 与 `macro_exit_candidate`；严防“前部申请工作缓冲 + 多步校验早退漏释放”及堆栈陷阱（按申请点与全出口配对，不只看栈顶）。
2. **L2 Callee 分配传出漏释放**：核查 `ownership_out_candidate=true`（返回值/`&out` 出参）调用方成败分支释放及 helper 内部半初始化报错自清理。
3. **L3 浅释放（Indirect Leak）**：核查 `destroy`/`free`/`reset`/`clear` 在 `free(obj)` 或 `memset(obj,0,...)` 前是否递归释放全部动态子成员。
4. **L4 覆盖旧指针未先释放**：对照 `overwrite_lines`，核查循环/重配/重试二次赋新址前是否先释放旧块，及 `p = realloc(p, n)` 失败丢原块。
5. **L5 容器挂接/异步投递失败孤儿**：`list_add`/`hash_insert`/`enqueue`/`send`/异步提交失败或重复键被拒时是否兜底释放节点及子成员。
6. **L6 隐式堆分配与引用计数/Double Free**：`strdup`/`strndup`/`asprintf`/`realpath`/`getline`/`cJSON_*`、`new`/`new[]` 配平；引用计数失败漏 `put`/`unref` 及重复释放。
7. **L7 全局/静态并发惰性初始化竞态与重入覆写（严禁按单线程放行）**：对照 `global_alloc_assign`/`global_or_static_target` 及一切全局/`static` 指针赋值（含 `tmp` 中转、`&P` 出参），**严禁因 `if (P == NULL)` 或常驻缓冲直接排除**：核查① 并发路径无锁判空-申请-赋值 TOCTOU 覆写泄漏；② 建连/绑定链全局分配并发上限与持锁窗口；③ 恢复/重试/重载未判空未先释放旧块直接覆写。单线程启动初始化及带重入保护的显式诊断命令附保护引文记 `excluded`。
8. **L8 跨阶段/异步状态机异常中止孤儿**：升级分片→校验→刷写、握手协商、异步 IO/RPC 中，阶段 A 挂入控制块的子缓冲在阶段 B 遇拒单/断链/Reset/超时/中止/重入时是否漏回收。
9. **L9 Callee 失败消费契约不对称与半初始化析构失配**：核查 callee 失败时是否释放入参（防 caller/callee 双向释放 Double Free 或双漏）；核查 `destroy`/`finalize` 能否安全处理半初始化对象（未入链即 `list_del`、条件分配却无条件释放）。
10. **L10 自动清理/RAII 陷阱与非堆资源泄漏**：`__attribute__((cleanup))`/`__free()` 与 C++ RAII 按 LIFO 清理——资源声明早于 `guard(lock)` 会先解锁再清理致 UAF；清理器只判 `if (p)` 收 `ERR_PTR` 崩溃；移交所有权漏 `TAKE_PTR`/`no_free_ptr` 致 Double Free；FD 缺 `O_CLOEXEC`/`SOCK_CLOEXEC`/`MSG_CMSG_CLOEXEC` 跨 `fork`/`exec` 泄漏、`va_start`/`va_copy` 早退漏 `va_end`、DMA/mempool 额度失衡。
11. **量化三要素与启动期降噪**：`system_result` 必填**① 单次规模 ② 触发频率与累积上界（有界 vs `O(N)` 无界）③ 回收边界**。启动期一次性 `ENOMEM` 后退出由 OS 回收记 `excluded`（或单条 `Low` 汇总）。
12. **打桩配方**：常态/并发首连可达标 `static_proven`（窄窗配 `race_window_delay`）；内部失败配上下文敏感 `fault_return` 或 `leak_counter_probe` + LSan/计数判据。

## 轨道四：踩内存与跨线程/跨进程悬空访问（`memory_corruption`）

锚点：`track_topology.memory_anchors`（`cross_fn_dangling_candidate`、`unnullified_member_after_release`、`post_release_use_in_fn`、`shared_mem_or_slot_op`、`raw_memory_op`、`string_consume`）、`shared_access_matrix`、`risk_blueprint.memory_hazard_zones`：
1. **跨线程 / 跨进程 / DMA 释放后访问（头号主靶）**：
   - **Reference Budget 单行证明**：上报跨线程/异步 UAF 前在 `reasoning` 或 `interleaving_or_path` 写清 `budget: acquires=[...], releases=[...], free_reachable_without_pin=[proof]`（pin 含引用计数/持锁/RCU 读段）；有有效 pin 或同步排空则 `excluded`。
   - **池归还即逻辑释放（Pool Return = Logical Free）**：严禁因池/SHM 地址常驻不段错误否认 UAF；**逻辑释放后写必报**，**逻辑释放后读仅当脏值驱动关键分支/索引/长度决策时上报**。
   - **销毁注销时序、RCU 宽限期与自重启任务**：释放/归还前须**先摘链断新读者 → 再同步排空/等宽限期（`synchronize_rcu`/`timer_shutdown_sync`/`cancel_work_sync`/`join`，须封死回调自重启 `mod_timer`/重入队）→ 最后释放**。
   - **DMA 未停先放缓冲踩内存**：超时/中止/复位时屏蔽中断不停在途总线主控 DMA，未先硬停 DMA 并清保存指针即放缓冲或调 cache invalidate 必踩复用内存；警惕未按 cache line 对齐的 DMA 缓冲 invalidate 误擦相邻字段。
   - **跨锁/跨休眠裸指针、无世代号池/SHM 槽位复用与引用计数归零窗口**：解锁后继续读写旧裸指针；槽位复用缺锁与 `gen`/`epoch`/`magic` 校验；非原子递减或 `put`/`unref` 后继续读字段。
2. **共享内存 Double-Fetch 与 `realloc` 别名悬空**：跨进程 SHM/RingBuffer/用户态内存先读 `len`/`offset`/`hdr` 校验后再二次直读拷贝或索引，对端篡改击穿校验；`realloc` 移动堆块后其余局部/结构体/链表旧指针别名全部悬空。
3. **空间越界写、类型混淆、算术溢出与未初始化内存**：`memcpy`/`memmove`/`memset`/`strcpy` 长度错算（负转 `size_t`、无符号减法下溢、`n * sizeof(T)` 与 `(a + b - 1) / b` 回绕、`sizeof(指针)`、未扣包头、移位超位宽）；**`snprintf` 返回欲写长度而非实际写入长度**累加偏移越界；`memcmp`/`strncmp` 长度取自长缓冲越界读；数组/RingBuffer 下标越界；按外部 tag 强转为更大扩展结构体、`union` 错 tag 读、`void*` 回调强转错型、受控 `static_cast`；`qsort` 非传递比较器（`a - b` 溢出）驱动越界写；未初始化栈/padding 字节外泄或野指针解引用。
4. **堆缓冲内容契约：未初始化与缺终止符**：非清零分配（`malloc`/`realloc`/自研 `alloc` 未 `memset`，区别于 `calloc`/`zalloc`）→ 部分写入（按长度 `memcpy`/`memcpy_s`、`strncpy`/`strncpy_s` 截断不补 `\0`、按分隔符或单批上限截取、错误/提前退出后半填充）→ 跨函数传出后被按字符串/结构语义消费（`strlen`/`strchr`/`strstr`/`strtok`/`sscanf`/`strtol`/`atoi`/`%s` 日志/`strcmp`/拿内容字段比对判定分支），逐条核查消费前是否保证零终止或有显式长度上界；同时核查长度语义错位（含/不含终止符、字节数 vs 元素数）。要求沿调用方追到消费点，上报时在 `interleaving_or_path` 写出“申请点→写入点→消费点”三段；触发依赖规模阈值/堆残留时标 `needs_runtime_verification`，打桩用 `memory_poison_or_bound_probe`（申请后填充非零毒化字节，观测越界读/解析异常）。
5. **打桩配方**：`interleaving_or_path` 写精确交错、Double-Fetch 篡改窗或越界算式；运行时抓现场标 `needs_runtime_verification`，配 `memory_poison_or_bound_probe` 或 `race_window_delay`（毒化 `0xdeadbeef` + 延迟 + ASAN/PageGuard 观测）。
