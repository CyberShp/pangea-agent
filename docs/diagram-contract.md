# 流程图格式诊断与修正

新场景在 `record_contracts.diagram` 冻结 `flow-only-v1`。分析只交付 `behavior-flow-v1` 的节点、连线、路径和证据，由宿主渲染流程图。新任务不分配额外的图表复核合同，写入响应、补正提示和报告只显示流程图诊断。读取含旧字段的正文时保留原始记录，不据此追加绘图或核对任务。

Python `diagram_contract.diagram_diagnostics` 与 Companion `src/diagram-contract.js` 的 `diagramDiagnostics` 根据同一冻结合同工作。使用 `verification/diagram_contract.py --js-root <companion目录>` 对照新旧两套合同的完整诊断结果。

`flow_schema.check_flow_structure` 继续执行写入格式检查。业务流程的字段类型、枚举、ID 和引用诊断沿用原规则。路径稳定性另由 `flow_stability_warnings` 检查。Python 不判定语义完整性或补写业务内容。

| classification | 含义 | 处理 |
| --- | --- | --- |
| invalid | 确定性字段类型、枚举或引用不符 | warning，保存原值，本轮提示原 worker 局部修正 |
| valid_but_unsupported | 已知合法的旧文字流程不能绘制为结构图 | info，展示能力边界，不追责旧 worker |
| unknown | 未知格式版本 | info，保留原结论，不假设合法或完成 |
| missing | 当前合同要求的流程字段未提供 | info，保留已有结果，请原 worker 确认 |

旧任务显式冻结 `diagram-contract-v1` 时继续使用原诊断。旧任务已有的 `sequence-path-review-v1` 仍按原冻结规则处理。没有声明合同的历史数据不追补诊断。已有报告和源记录不改写。

显式 `main_path_ids` 数组或 `layout_version=stable-v1` 均使用声明主路径，不以 paths[0] 推测。

保存到 result.warnings 的每条诊断含 `kind=diagram_format_diagnostic`、contract_version、
diagram、field、code、classification、severity、message，以及 exact result_path/data_root/
run_id/action_id/task_id、record_id、record_revision。`revision` 是诊断产生时的记录修订，
result.revision 后续增长不会使未修正记录的诊断消失。

`current_result_warnings` / companion `currentResultWarnings` 同时处理旧格式路径提示。
已知 contract hint 以同一 result 内的显式 record_id 与 supersedes 为依据退休，旧 hint
没有 revision 时不补猜 revision；无 record_id、未知 kind、显式外部 action/binding 的
提示保留。diagram 类继续使用原有严格 record_revision/binding 过滤。
`read_records.warnings` 仍是历史原文，`current_warnings` 是当前投影；默认 compact、完成验证、
报告使用当前投影，显式 include_history 保留历史。

旧 validation 曾把 warning 压成 `progress.degradations` 的 action_id + message。
当前概览与报告只在已验证具体 action/result 中找到精确同文、显式退役的原 warning，
且没有任何当前同文 warning 时，才从当前待处理项省去该镜像。当前同文、无身份旧提示和
其他 action 的同文提示均保留；原 progress/result 不修改。新 validation 同时保留
source_warning 身份，插件的 workflow.diagnostic_history 保留原 degradation 列表。

读写与完成响应提供 `diagram_diagnostics` 当前投影；compact 当前视图把这些诊断作为 warning
项目分页返回。报告/UI 用 `active_diagram_diagnostics` / `activeDiagramDiagnostics`，只显示
当前 binding 中尚未 supersede 的同修订记录；历史 warnings 和原始结果始终保留。
历史数据兼容：旧 Graph 通过 `copy_result_for_closure` 显式复制原结果到 closure 的新 action/result_path，
保留同一个 task_id，并在 source_diagnostic 保留原诊断身份。未修正的有效诊断继续可见。

写入成功后的 repair_hint 直接回给当前 worker，要求同 task/result_path 的 supersedes 修正。
如果提示被忽略，诊断保留在报告；没有新自动续接，不以固定重试次数判失败。
等待修复沿用现有身份/路径/不可读取结果规则；未提交完成声明或声明未完成不会成为成功交付。
