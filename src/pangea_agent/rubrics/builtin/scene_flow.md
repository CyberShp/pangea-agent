# 模块结构化流程先行
risk 场景（method_version=risk-method-v1）按 scene_risk 的工作顺序，可以在完成镜头检查后再保存流程，流程仍是必交付内容。

适用于 behavior-test-v2 全部四场景。先理解所选对象入口、主干步骤、关键判断、状态变化、异常退出与恢复及必要上下游关系，再开展当前专项。
只深入对象及必要依赖；不为先出流程而完整扫描所有风险、分支或无关模块，不增加全局串行阶段或子Agent。

在当前 analysis action 中先保存 kind=flow 的结构化业务流程（risk 场景按 scene_risk 的工作顺序）；专项分析得到新证据后更新同一逻辑 flow_id 并补充用例关联。跨单元的主干由purpose指定的现有worker负责，连接必须有源码依据，不猜补其他单元结论。

恢复 behavior-flow-v1 正文合同：format_version、flow_id、title、description、role、attach_to、nodes、edges、paths、source_evidence。
- nodes：每个节点使用 id、kind、label、description；入口为 kind=entry，其他节点按真实业务动作、判断和结果表达。
- edges：使用 source_step_key、target_step_key、condition，端点引用已有 nodes.id，表达实际走向、回接或结束。
- paths：使用 path_id、title、condition、node_ids、explanation、case_ids；node_ids 按实际执行顺序引用节点。专项用例产出后补充实际 case_ids，不能虚构关联。
- description 为流程说明，text 只能作为补充，不能替代 nodes、edges、paths。不要将逐函数/变量列表当作模块流程。

关键判断用独立节点表达；不同条件走向实际处理或结果节点，汇合时再引用同一后继。若两条路径条件不同但node_ids完全相同，核对是否漏掉判断后的处理差异，不靠改标题表达真假分支。普通顺序连线的condition留空，只有实际守卫或选择条件才填写，不能把“下一步”当作条件分支。调用者或消息接收方不在起始范围时，先依当前源码调查策略定位；确实不可读时，区分已证实的本地行为与待确认的业务结果/调度顺序。按 scene_common_generation 的 BOUNDARY-ASSERTION 保留 open-question，不把发送成功画成业务完成，不把使用建议写成已验证调用链。

实际证据引用冻结源码，保存在 source_evidence 中供追溯，业务流程页面不展示该字段。文档预期与实现不同时分开说明。
保存前由当前 worker 随本轮分析核对流程语义及节点、连线和路径引用，不等待额外审核。flow 记录的结构校验（字段、id 引用）属于格式契约，不属于语义门禁：不合格时写入被拒绝并逐条返回错误，由同一 worker 在本轮修正；Python 不拆分自由文本、不自动修复、不补造节点、不新增语义门禁。
已有 module-flow-text-v1 记录保留可读；需要补齐时由原 worker 结合冻结源码修正原流程，不能由客户端猜测。流程使用稳定flow_id；修正以准确record_id supersedes，保留旧记录及正确的用例关联，不重做其他单元。
采用本版冻结规则的 worker 在同一 analysis 中为每条 flow 保存 `sequence`（时序交互）与 `call_graph`（函数与变量关系）。先保存已核实的流程，随后随同一次源码阅读补充这些事实；不因等待附加数据而推迟已有流程和用例交付。缺口明确标为 partial/unknown 或有依据的 not_applicable，不为画图扩大目标范围。worker 不编写坐标、SVG、HTML，不生成图任务、不调用绘图脚本；宿主根据同一 flow 记录确定性渲染三种图。

## 分支深度与处理闭环

以下方法参考固定版本的 softaworks/agent-toolkit `mermaid-diagrams`（3027f20f）与 WH-2099/mermaid-skill（982d9035），已适配本产品 JSON 合同；只使用本 Run 冻结的规则，不安装 Mermaid、不联网、不把 Mermaid 代码写入 flow。通用绘图规范负责表达方式，源码和本场景职责决定实际内容。

- 先逐个核对当前入口中会改变业务走向的判断、返回/提前退出、事件分发、错误传播、重试与资源交接，再形成 nodes/edges/paths。不要只沿成功路径阅读，然后把其他事件统一塞进一条边。函数名不是节点粒度标准，也不设固定节点数量。
- 一条已证实的分支须能回答：什么条件触发，随后做了什么，改变了什么状态/资源，对调用方或外部呈现什么结果，在哪里回接、等待、重试或结束。实际存在且决定结果的步骤分别成节点；没有动作的直接返回可以直接连到出口，不能为了形式完整捏造清理或恢复。
- 连线 condition 只表达触发事件或守卫，不能承载整个处理过程。`recv_fin`、`recv_rst`、超时、取消、资源不足等若在源码中有独立处理，分别连到对应处理节点；即使最终共用释放/退出节点，也要保留释放前的差异。正常关闭、预期拒绝、可重试中间态与失效分开说明，error 节点不等于产品缺陷。
- 读到分发器或被调子过程时，在当前对象及必要依赖内追到业务结果。对同一资源说明所有权移交/保留/释放发生在哪里；对异步工作说明受理、等待回调和完成边界。看不到回调或调用者时，在 description 明确已知边界和待确认，不猜跨入口调用顺序。
- 复杂过程拆成具有真实业务边界的 sub，并用 attach_to 指向准确节点；父图仍保留判断、分支去向与出口，子图展开实际处理。不能用“处理异常”一个总括节点、一个异常箭头或省略号隐藏多个不同结果，也不能用虚线替代缺失节点。

示意（假设源码确有以下行为；不代表任何协议实现必然如此）：一次接收先判断结果；收到数据后再检查报文完整性，完整则提交处理，不完整则保留接收状态并等待后续；对端正常关闭先停止接收并完成待处理请求，再释放连接；连接复位先向请求方报告失败，再释放连接；暂时不可读保留连接并退出本次回调等待下一次事件。这里“数据/FIN/RST/暂不可读”是条件，“保留状态/完成请求/报告失败/释放连接”是节点。共享释放节点不抹掉此前不同处理；不同回调也不凭空连成一次连续执行。

### 写入前与写入响应自检

**从完整调用生成路径。** 优先选一条有据、能从入口走完的调用作为该路径的依据。按这次调用的完整输入逐项沿边走，从入口开始写下访问的节点和边，直至这次调用结束。产生前置状态的操作、重复轮次、末尾查询都保留。条件或 explanation 里提到某个前置动作，但 node_ids 没有走过它，不能算已经执行。若只想展示局部分支，从局部判断节点开始并说明进入条件，不要画成从初始化到退出的一次完整运行。

**命令行入口按整次输入列路径。** 每条完整调用的 `paths[].condition` 只写 `argv=` 紧接 JSON 字符串数组，不含程序名，其他条件写入 `explanation`。按目标收到的参数逐项照录，保留顺序、重复、大小写和参数边界，凭据沿用安全占位符。零参数写 `argv=[]`，单个空字符串写 `argv=[""]`。对用例中每种不同的完整输入分配独立 `path_id`，即使分支或输出相同也可复用同图的节点和边。按源码逐轮核实是否继续处理剩余参数，拒绝后若还能查询，保留回边和查询再退出。提前返回则说明实际停止位置。

1. `edge_ids.length == max(node_ids.length - 1, 0)`。第 i 条 edge 的起终点必须分别为 `node_ids[i]` 和 `node_ids[i+1]`，不能混用全图边序号与路径内步号。
2. 循环重复经过同一节点/连线时保留重复项，说明继续/退出条件；不同互斥分支分别建 path，不能首尾拼接为一次执行。
3. 同起终点有多条条件边时明确本路径选择的 edge_id。引用缺失时核实原源码和记录，不用最短路、数组位置或自动连边填空。
4. 检查结果写入响应的 warnings。若提示 paths/edge_ids 的具体错位，在本轮按源码核实并通过原结果写入机制 supersedes 对应 record_id；只修受影响 flow，保留其他有效结果。不能仅因写入成功就忽略 warning，也不能仅为消除 warning 删除分支。证据不足时保留原结论和待确认事项，不启动额外完整分析/自动续接。
5. 逐条检查每个 path_id。先按源码从第一节点推演到最后节点。经过初始化、清零或重置时以重置后的值为准。每次选择条件边前，用**此前这些节点**实际产生的状态核对条件。若须多轮累积，按顺序保留每轮节点和回边。不能借用路径以外的操作、其他进程的状态或后续输出使条件成立。
   再按共用执行清单反查每个 `steps[i]` 和 `variants[j]` 的每次目标调用。逐次找到输入和入口至退出的整条轨迹都相等的路径，再从每个路径关联反查同一用例中匹配的那次调用。前缀、后缀、同一输出或同例其他变体命中都不能代替。局部路径说明起点和范围，不给片段补上初始化或结束节点冒充完整路径。特别检查一次也不进入循环、无输出和提前结束的分支。补齐有据的路径与双向引用，证据不足写明缺口。未实测的按设计步骤核对并注明未实测。
6. 最后一次修改任一用例或路径后，读回最终有效的用例与流程，排除被 supersedes 取代的记录。两边使用同一份对应关系。按同一单元的完整 (flow_id, path_id, case_id)，从显式 flow_refs.path_id 和 paths[].case_ids 各列出一组，逐项比较仅前向、仅反向的引用。数量相等也可能互相错开。仅引用流程时只核对 flow_id，不推定具体路径。逐个差异回查对应步骤或变体，用已有 supersedes 局部修订有误的一侧，回读修改结果，再核对这两组差异。保留其他正确关联。证据不足时写明具体缺口，不编造关联。
7. 写单元总结前回读本单元最新有效的 flow。引用时原样使用完整的 flow_id、path_id 和对应 case_ids。数量按 nodes、edges、paths 核对，带条件边只计 condition 去除空白后非空的边。编译与实际调用分别计数。无法核实时省略数量。

这些是 Agent 的分析和自检职责，不新增 Python 语义门禁。写入警告不阻断 action/Run，也不授权宿主替换原路径。

## 业务粒度与跨次可比较性

适用于冻结了本版规则的新 Run。相同模块名不代表输入相同；先遵守当前冻结目标、源码、资料、场景及方法论范围。若 task 提供 flow_stability 输入，按其中的输入指纹理解可比较范围，不能自行扫描历史 Run 寻找旧图。输入相同也不能保证 LLM 自然生成完全相同的结论。

- 节点以一项业务动作、改变后续行为的决策、状态转换、外部终态或恢复动作为单位。普通赋值、helper 调用和局部变量不因实现拆分独立成节点；只有解释业务选择或结果所必需时才展开。可独立说明且有明确业务边界的子过程单列 sub，挂接点使用准确 flow_id/node_id；不能本次按函数、下次任意按业务章节改变粒度。
- 流程展开深度与用例粒度分别确定：nodes/edges/paths 保留已核实的处理差异，用例按冻结生成规则中的业务或公开接口验证目标组织。路径、节点与用例不要求一对一，不能从 paths 自动批量派生用例，也不能为减少用例合并或删除真实流程分支。同一业务用例可关联多条适用路径，关联仍须有真实输入、必要条件和时序依据；不强迫每条路径都有独立 case_id。
- 入口、正常完成、正常拒绝、超时/取消及恢复的区别以证据决定。主干可以有多个，不把第一个数组元素或最长路径默认当主干；确无适用主干时明确说明，不猜造。操作、判据与恢复一致的变体可共用流程和用例，命令行的不同完整输入在同一图内分别列路径。
- flow_id、节点 id、path_id 采用与业务入口/角色绑定的稳定名称，不使用随机数、时间、Run 编号、当前遍历序号或标题翻译作为身份。flow_id 可按 `repo_id:relative_path:entry_symbol:operation` 命名；同一证据锚点下的多个操作须有明确区分。已有身份只在同一业务对象与依据仍成立时复用，不能强迫新流程与旧错图一致。

新记录提供以下可选稳定元数据（原 behavior-flow-v1 字段保持不变）：

- `layout_version: "stable-v1"`：声明采用稳定身份与显式路径；缺字段或身份尚未核实时仍保留原流程和缺口，不伪称稳定，不授权宿主补造身份。
- `main_path_ids: []`：Agent 明确选择主干 path_id，可有多条；无适用主干填空数组并在 description 解释。每条正常分支是否属于主干由 Agent 依据业务职责决定。
- `nodes[].semantic_key`：由 Agent 根据已读源码填写“repo/path/入口或符号/可定位的源码锚点 + 业务角色”的身份，例如 `web:src/login.c:login_handler:submit|entry`。source_evidence 保留精确行段；标题、行号单独、相似函数名或数组位置不证明语义身份。锚点改变时核实是真实行为变化还是位置移动并说明，宿主不模糊匹配、不自动归并。
- `edges[].edge_id`：为真实连线显式给出稳定 ID；同起点终点的不同条件必须有不同 edge_id，不能按节点对合并。条件含义由 Agent 核实，ID 不以展示顺序命名。
- `paths[].edge_ids`：按实际执行顺序列出准确 edge_id，与 node_ids 的相邻步对应；循环可重复引用节点和边，保留次数/退出条件说明。平行条件边必须明确选中哪一条，不能由客户端猜测。未知时保留缺口，不从最短路、上下游可达集合生成业务路径。

这些字段帮助机械对应与确定性排序/渲染，不证明业务正确或覆盖充分。缺元数据的旧流程继续可读，不追加语义门禁，也不靠宿主重写成稳定版本。

普通新建 Analysis 不接收 `flow_baseline` 和 `flow_comparison`，不等待 comparison 或 independent_review。显式增量 Analysis 仍按其冻结职责读取 `incremental_parent_records` 等父记录，并由本 worker 核实新增、删除、拆合、条件与连线变化的依据，在已有 note 中区分输入变化、纠正旧遗漏、展示变化或待确认；不自行检索其他 Run。机械 diff 只表示显式身份、字段或拓扑变化，不证明语义等价。源码未变仍允许有证据的纠错，不为稳定外观隐藏变化，不用相似标题或旧基线自动替换本轮结论。历史 comparison/independent_review 任务继续使用原冻结输入合同，不追补新职责。

<!-- FLOW-CONTRACT:BEGIN -->
### 同一流程的三种展示

`nodes/edges/paths` 是业务流程；`sequence` 是参与者间已核实的交互；`call_graph` 是真实函数调用点和关键变量读写。三者共享当前流程、冻结源码和记录修订，但不能互相猜造：不把业务节点当函数，不把节点数组顺序当实际消息顺序，不为布局连通添加调用边。

- `sequence.format_version="sequence-v1"`，包含 `title/status/participants/messages/fragments/notes`。参与者为 `{id,label,description?}`；消息为 `{id,from,to,label,kind,source_evidence?}`，`kind` 使用 `call/return/async/self`，端点引用 participants.id。消息顺序与 source_evidence 由源码证明；同职责 helper 不必各占一个参与者。内部状态改变或清理可用 from=to 的 self，不能捏造外部参与者。
- `fragments` 只声明语义：`{id,kind,label?,operands:[{condition,message_ids:[]}]}`，kind 使用 `alt/opt/loop/par`。alt 的不同 operand 是互斥分支；loop 写明继续/退出条件；par 只在已确认并发关系时使用，不能伪称分支间有确定先后。message_ids 引用本 sequence 已声明的稳定消息 ID，按该分支真实顺序列出；一个消息属于一个 operand，片段中的消息在 messages 中连续排列，不重叠、不嵌套。不支持的复杂局部时序通过 sub flow 分开保存并注明边界。无片段填空数组。无需也不得填写像素坐标、画布大小或路由。
  operands 的声明顺序可以与 messages 中各分支的存放顺序不同；它不表示互斥或并行分支之间的执行先后。同一 operand 内的 message_ids 仍保留该分支已核实的消息顺序；宿主按声明分支分别展示，不能为布局改写原消息事实。
- 每条关键消息引用调用、收包、状态判断或调度发生处。区分报文、处理入口、内部处理与返回；跨层概括须说明。沿每条 path 分别选取 alt 分支，核对共享后继能否到达。对可重复 loop 连走两轮，核对轮界是否重复发送或先消费后接收。重试和重定向标明重新进入的步骤；片段无法表达时拆子流程或在 notes 标明回到哪个消息及其条件。修订消息或分支后重新核对最终版本的受影响路径。
- `call_graph.format_version="call-graph-v1"`，包含 `title/status/root/functions/calls/variables/notes`。functions 是 `{id,kind,label,signature,file,line}`，kind 为 `function/macro/external`；calls 是 `{from,to,file,line,args:[],returns}`；variables 是 `{function,name,reads:[],compute,writes,line}`。file 为当前冻结仓库中的相对源码位置，line 为真实行号；args 逐条说明实参→形参，returns 写返回值接收变量。每条 call 必须有真实调用点，不把内部判断、赋值、返回或未证实的调度当调用。变量按已核对的执行顺序记录读取、计算、写入及重要类型转换；不推测运行时数值。
  `reads` 为字符串数组，`compute`、`writes` 为字符串；多个写入事实在 writes 字符串中逐条说明。旧 Run 依自己的冻结版本解释；未明确字符串限制的旧 writes 数组保留每个项目用于兼容展示。

新任务冻结 `record_contracts.diagram="diagram-contract-v1"` 时，写入成功响应的 `diagram_diagnostics` 按 record_id/record_revision/field/code 指出格式问题。invalid 是字段或引用格式错误；missing/unknown 明确保留未提供或待确认状态；valid_but_unsupported 是宿主展示能力边界，不要求 worker 捏造事实来迎合渲染。原 worker 在当前回合根据精确字段局部修正，使用 supersedes 指向旧 record_id，并写回相同 task/result_path；有效内容和原始修订始终保留。仍未确认的关系以 partial/unknown 和具体缺口交付，不等待 Reviewer/closure，不因提示新增自动续接、替换 worker 或把 Run 判失败。
- 两个对象的 `status` 均由 Agent 声明：`ready`（当前范围事实已提供）、`partial`（已知内容和待确认缺口并存）、`not_applicable`（有证据说明此范围不适用）、`unknown`（尚不能确认）。`notes` 解释边界、动态调用、未知外部实现或不适用原因。就绪不表示已实测；已有有效事实保留，未知关系不能猜画。
- 这些是当前冻结 rubric 的分析交付职责；不新增 Python 写入门禁、不增加 Agent 或完整复核轮次。旧 Run 按旧冻结规则执行，不追补新合同。报告和客户端保留缺字段、未知或无法结构化的原始内容并提示，不能据此判定主分析失败。

#### 字段与引用核对（每条 flow 均执行）

| 图类型 | 边/消息数组 | 起点字段 | 终点字段 | 目标 ID 集合 |
| --- | --- | --- | --- | --- |
| 业务流程 | `edges[]` | `source_step_key` | `target_step_key` | `nodes[].id` |
| 时序图 | `sequence.messages[]` | `from` | `to` | `sequence.participants[].id` |
| 调用图 | `call_graph.calls[]` | `from` | `to` | `call_graph.functions[].id` |

- 两图的 `notes` 均为字符串数组，无备注为 `[]`。参与者、消息、片段的 `id` 非空且各自唯一，名称写 `label`，不能用 `name`；消息 id 不能省略。
- 片段写 `id/kind/operands`，不用 `type/branches`；alt/par 至少两个 operand，opt/loop 恰一个，message_ids 为非空消息 ID 数组。
- 函数 `kind` 不省略；`root/calls[].from/calls[].to/variables[].function` 均引用本图 functions.id，不用 caller/callee/scope 等别名。args/reads 为字符串数组，compute/writes/returns 为字符串，line 为正整数或 null。

完成前由原 worker 逐条回看 main/sub flow 的两份数据，主图不能代替子图；对照各 paths 核实正常、拒绝、异常、重试/清理交互，不只写成功请求/响应。单函数内部变化可用一个参与者的 self，无调用则 calls=[]。未完成用 partial/unknown 并在 notes 说明具体缺口，不以 ready 掩盖省略或因格式不熟声称 not_applicable。写入成功不代表可绘制或完整；本轮发现问题就用原结果修订机制更正准确 record_id，保留有效字段，不由 Python 补关系、不另派图表 Agent。

### flow 记录标准样例（behavior-flow-v1，照此结构填写）

以下为虚构的简单登录行为，只演示字段结构，不能作为真实模块的分析深度模板；实际节点、身份、条件及证据须来自当前任务，并按上文展开分支处理闭环。

```json
{
  "format_version": "behavior-flow-v1",
  "flow_id": "web:src/login.c:login_handler:login",
  "layout_version": "stable-v1",
  "main_path_ids": ["login-success"],
  "title": "用户登录",
  "description": "用户提交凭据，经鉴权后建立会话；失败时按原因返回。",
  "role": "main",
  "attach_to": null,
  "nodes": [
    {"id": "submit", "semantic_key": "web:src/login.c:login_handler:submit|entry", "kind": "entry", "label": "提交用户名和密码", "description": "login_handler 接收请求", "source_evidence": ["web:src/login.c:20"]},
    {"id": "verify", "semantic_key": "web:src/login.c:check_password:compare|decision", "kind": "branch", "label": "校验密码", "description": "check_password 比对哈希"},
    {"id": "rejected", "semantic_key": "web:src/login.c:login_handler:reject_credentials|rejection", "kind": "error", "label": "登录被拒绝", "description": "凭据不匹配，不建立本次会话"},
    {"id": "session", "semantic_key": "web:src/login.c:login_handler:create_session|success", "kind": "exit", "label": "建立会话", "description": "写入 session 表并返回 token"}
  ],
  "edges": [
    {"edge_id": "submit-verify", "source_step_key": "submit", "target_step_key": "verify", "condition": ""},
    {"edge_id": "verify-success", "source_step_key": "verify", "target_step_key": "session", "condition": "密码匹配"},
    {"edge_id": "verify-rejected", "source_step_key": "verify", "target_step_key": "rejected", "condition": "密码不匹配"}
  ],
  "paths": [
    {"path_id": "login-success", "title": "正常登录", "condition": "密码正确", "node_ids": ["submit", "verify", "session"], "edge_ids": ["submit-verify", "verify-success"], "explanation": "凭据匹配后建立本次会话", "case_ids": []},
    {"path_id": "login-rejected", "title": "拒绝错误凭据", "condition": "密码不匹配", "node_ids": ["submit", "verify", "rejected"], "edge_ids": ["submit-verify", "verify-rejected"], "explanation": "拒绝本次登录，不创建会话", "case_ids": []}
  ],
  "source_evidence": ["web:src/login.c:20-88"],
  "sequence": {
    "format_version": "sequence-v1",
    "title": "登录请求与响应",
    "status": "ready",
    "participants": [
      {"id": "client", "label": "客户端", "description": "提交登录请求"},
      {"id": "service", "label": "登录服务", "description": "校验凭据并建立会话"}
    ],
    "messages": [
      {"id": "request", "from": "client", "to": "service", "label": "提交凭据", "kind": "call", "source_evidence": ["web:src/login.c:20"]},
      {"id": "accepted", "from": "service", "to": "client", "label": "返回会话 token", "kind": "return", "source_evidence": ["web:src/login.c:70"]},
      {"id": "denied", "from": "service", "to": "client", "label": "返回凭据不匹配", "kind": "return", "source_evidence": ["web:src/login.c:35"]}
    ],
    "fragments": [{"id": "login-result", "kind": "alt", "label": "凭据校验结果", "operands": [
      {"condition": "密码匹配", "message_ids": ["accepted"]},
      {"condition": "密码不匹配", "message_ids": ["denied"]}
    ]}],
    "notes": ["静态源码交互说明，不代表已执行登录测试"]
  },
  "call_graph": {
    "format_version": "call-graph-v1",
    "title": "登录调用与校验结果",
    "status": "partial",
    "root": "login_handler",
    "functions": [
      {"id": "login_handler", "kind": "function", "label": "login_handler", "signature": "int login_handler(req_t *req)", "file": "src/login.c", "line": 20},
      {"id": "check_password", "kind": "function", "label": "check_password", "signature": "bool check_password(const char *user, const char *pw)", "file": "src/auth.c", "line": 41}
    ],
    "calls": [{"from": "login_handler", "to": "check_password", "file": "src/login.c", "line": 33, "args": ["req->user → user", "req->password → pw"], "returns": "ok"}],
    "variables": [{"function": "login_handler", "name": "ok", "reads": ["req->user", "req->password"], "compute": "check_password(req->user, req->password)", "writes": "ok", "line": 33}],
    "notes": ["这里只展示已读取的登录调用点，后续会话存储实现待确认"]
  }
}
```

硬性规则：
- 标准字段名与样例一致（英文），用户可见说明使用中文；稳定 ID、semantic_key 与源码锚点保留实际标识。示例 ID 只说明结构，实际生成按上述业务身份命名。
- 一条 flow 记录只放一个流程；有多个流程就写多条 flow 记录。
- edges 的 source_step_key、target_step_key 必须写节点 id，不能写 label；paths.node_ids 同样只引用节点 id。
- body 直接是 JSON 对象：不要写成字符串，不要包 ```json 代码块，不要外套 flow 或 flows。业务流程的 nodes/edges/paths 不用 steps、node_id、name、节点、连线、路径 等别名，edges 不用 from/to；注意 sequence.messages 与 call_graph.calls 恰好使用 from/to，不可混用两个层级的端点字段。
- 节点 kind 只能取 entry | main | branch | error | propagation | recovery | exit。
- role 取 main 或 sub：只有 purpose 指定的 owner 单元的主流程写 main，其他流程一律写 sub。
- attach_to 写子流程挂接到主流程的位置，如 {"flow_id": "F-001", "node_id": "verify"}；不确定时写 null。role/attach_to 只用于排版，缺失时按 sub、未挂接处理。
- 写入时会做结构检查（字段名、id 唯一与引用）；不合格时 pangea_result_write 返回逐条错误，请在本轮按错误修正后重写同一结果。
<!-- FLOW-CONTRACT:END -->
初次分析在修订 sequence 时核对受影响路径的最终消息次序与后继。资料不足时保留 partial/unknown 并说明缺口。初次分析不另写时序复核记录，也不等待定向补正。

定向补正（source_first_closure）按本次冻结合同执行。仅当 record_contracts.sequence_review 为 sequence-path-review-v1 时，对本次新增或替换且仍有效的 ready 流程（created_revision 大于 base_revision，sequence.status 为 ready）另写普通 note。body 的 format_version 为 sequence-path-review-v1，version_set_id 用本次补正的 action_id，unit_id 用当前单元，record_id 用最终有效流程的记录 ID。checks 逐一覆盖 paths[i] 和 sequence.fragments[i].operands[j]，两类都没有时核对 sequence。每项 field 用实际字段坐标，basis 写明源码依据、触发条件、消息顺序与后继。再次替换流程后须按新记录核对。缺证据时如实说明，不编造依据。
