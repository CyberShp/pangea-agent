# Lua 四轨深潜检查规程（risk-method-v2）

配合 `scene_risk_v2.md` 使用，严格遵守 Lua 语义（仅 `nil`/`false` 为假、`0` 和 `""` 为真、区分 `error()` 抛错与 `nil, err` 双返回、`__gc`/`__close` 时机不可依赖、C 扩展与 FFI 越过 Lua GC 安全边界）。四条轨道主责正交、避免重复巡检；但已查实源码铁证的跨轨真缺陷须直接按其真实 `track` 记录，严禁推诿丢弃。

## 轨道一：异常分支与状态回滚（`error_rollback`）

以 `track_topology.error_slices`、`risk_blueprint.transaction_chains` 和 `state_invariants` 为锚点：
1. **半提交状态与耦合表回滚**：枚举修改 `self.*`、模块级表、计数/索引缓存或外部注册/订阅状态之后可能抛错（`error`/`assert`/未保护的 `skynet.call`/表索引 `nil`）或提前返回的路径，核对前置变更与耦合元数据是否逆序完整撤销。
2. **异常约定混用与真值陷阱**：检查调用方用 `pcall`/`xpcall` 还是检查 `nil, err` 双返回；混用导致错误被吞没、丢弃 `pcall` 第一返回值、把错误表当字符串拼接，或误把合法返回值 `0`/`""` 当失败分支处理时记为风险。
3. **重入脏态与不变量破损**：核查失败被 `pcall` 捕获后，残留中间态、未清理的 `in_flight` 标志或破损的 `state_invariants` 是否污染下一次请求或重试。
4. **打桩配方**：无法由正常入参触发的下游 RPC/IO 异常标 `needs_runtime_verification`，配上下文敏感 `kind="fault_return"` 桩点并写明触发调用栈与第 N 次命中条件。

## 轨道二：存活态时序并发与协程交错（`concurrency_timing`）

以 `track_topology.concurrency_anchors` 中的 `lua_yield_point`、`lua_cross_yield_state` 和 `risk_blueprint.concurrency_contexts` 为锚点：
1. **存活对象跨 `yield` 状态漂移与重入乱序**：协程 A 在 `skynet.call`/`skynet.sleep`/`skynet.wait`/`coroutine.yield`/cosocket 等挂起点前读取 `self.*` 或模块状态，挂起期间协程 B 修改状态，A 恢复后未重读最新状态即基于过期快照覆写。上报必须写出 `协程 A @ file:line 挂起 → 协程 B @ file:line 修改 → 协程 A 恢复覆写` 的显式交错序列。
2. **模块级共享态与闭包 Upvalue 跨请求串态**：核查模块级变量、共享配置表或请求闭包捕获的 upvalue 在多协程并发请求间被原地修改导致相互污染。
3. **阻塞事件循环与协程永久挂死（Stranded Coroutines）**：核查非阻塞 worker/协程内误调同步阻塞 C/OS I/O（如阻塞 `io.*`/`os.execute`/慢 C 调用）卡死整服务事件循环；核查异常、超时或关闭路径是否漏唤醒 `skynet.wait`/等待队列中的挂起协程导致永久挂死。
4. **打桩配方**：依赖并发协程切换窗口的风险标 `needs_runtime_verification`，给出 `kind="race_window_delay"`（在 `yield` 前后注入延迟）及状态不变量观测判据。

## 轨道三：资源配平与泄漏（`resource_lifecycle`）

1. **异常与 `pcall` 路径句柄/订阅泄漏**：核对 `io.open`、socket/cosocket、临时订阅、信号监听、定时器、外部 DBus/RPC 注册在正常与 `pcall` 捕获异常路径上是否均显式关闭/注销（严禁仅依赖 `__gc`/`__close`）。
2. **无界表、闭包保活与“过大缓存间接保活 C 内存”**：核查按请求/会话写入的模块级表、订阅表、回调注册表在断连/异常/超时分支是否摘除；核查长生命周期闭包 upvalue 隐式捕获大表/C 句柄导致跨请求保活泄漏；核查容量过大或缺少淘汰触发的缓存（如 LRU）滞留底层 C/OpenSSL/FFI 对象，造成 Lua 堆平稳但进程 Glibc RSS 线性无界增长。
3. **模块级资源跨 `yield` 惰性初始化竞态与重载覆写泄漏**：核查 `if not M.handle then M.handle = create_or_open() end` 过程中若含 `skynet.call`/socket 等挂起点且缺少 singleflight 互斥，多个并发协程同时判空将重复创建资源并覆写 `M.handle` 导致旧句柄/定时器泄漏；同时核查重连/重载路径覆写模块级句柄前是否先关闭旧资源。
4. **连接池/复用池异常脏归还与漏归还**：核查 cosocket/连接池在超时、解析失败或异常分支是否漏关闭/漏归还，或将仍残留半读数据/错误状态的脏连接误放回 keepalive 池污染下一次请求。
5. **危害量化三要素**：在 `system_result` 写明单次泄漏规模（Lua 表项/FD/C 侧字节）、触发频率与累积模型及回收边界。

## 轨道四：销毁后跨流悬空访问与底层踩内存（`memory_corruption`）

以 `track_topology.memory_anchors` 和 `risk_blueprint.memory_hazard_zones` 为锚点：
1. **销毁/复用后晚到协程或回调篡改（Slot/Session Reuse Stomp）**：会话、服务对象或池槽位销毁/归还后，未同步取消的 `skynet.timeout`/定时器、异步 RPC 回调或挂起恢复的协程持旧引用/旧 `session_id`（缺少 generation/epoch 校验）继续操作已清理或被新会话复用的表/C 对象（逻辑释放后写必报；逻辑释放后读在脏值驱动关键分支/索引时上报）。
2. **Lua C API 边界悬空指针与栈溢出**：核查 C 扩展获取 `lua_tolstring`/full userdata 内部指针后，在弹栈或调用可能触发 Lua GC 的 C API 之后继续解引用（UAF）；核查循环压栈缺 `lua_checkstack` 致 Lua 栈溢出踩内存；核查 `luaL_ref` 释放与底层 C 对象销毁顺序错位。
3. **LuaJIT FFI 生命周期悬空、重复释放与越界踩内存**：核查未在 Lua 侧锚定临时 `cdata`/FFI callback 导致底层 C 函数执行期间对象被 Lua GC 提前回收（UAF）；核查 `ffi.gc(ptr, free)` 析构器与手动 `free` 形成 Double Free；核查 `lightuserdata`/FFI 裸指针在 C 侧或共享内存释放后仍解引用，以及 `ffi.copy`/`ffi.fill`/`ffi.cast`/`string.unpack` 长度越界与类型混淆。
4. **打桩配方**：需验证 GC 时机或并发回调交错时标 `needs_runtime_verification`，配 `kind="race_window_delay"` 或 `"memory_poison_or_bound_probe"`（如强制 `collectgarbage("collect")` + 延迟回包 + ASAN 观测）。
