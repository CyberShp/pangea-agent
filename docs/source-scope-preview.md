# 显式源码范围预览

Desktop 新建分析先选择主仓的起始目录，再调用只读预览。

```powershell
python -m pangea_agent.cli.main source-scope-preview --data-root 'C:\Pangea\data' --repository 'storage' --source-scope '["tls"]'
```

返回标准 CLI envelope。`result` 包含 `preview_state=complete`、`normalized_scope`、全量去重 `matched_file_count`、`files[{relative_path,size_bytes}]`、`rules_revision`、`scope_revision`。此命令不创建 Run，不派发 Agent，不读取凭据。

预览、主责清单和按需结构索引共用目录扫描规则。选择 `src` 时，扫描默认略过其下的 `build`、`dist`、`third_party` 等目录。明确选择 `src/build` 或 `third_party/nvme` 时支持直接纳入。Git 元数据和内部运行目录（包括指向这些目录的别名）仍排除。越界路径和读取故障会显式失败，合法的空目录返回 0 个文件。

`scope_details` 列出每个起始目录的 `directory`、`matched_file_count`、`excluded`。排除统计区分默认略过的子目录、受保护路径、目录链接和无法识别语言的文件。重叠范围分别统计，整体按仓库和路径去重。可以混合选择受支持语言。总数为 0 时无法提交新分析。

新合同可带 `expected_scope_revision`。该版本绑定仓库、规范范围、枚举规则和文件路径集合，不表示源码内容版本；实际内容仍由原冻结流程复制保存。source-first 在输入冻结前、后核对当前文件集合；变化时返回 `SOURCE_SCOPE_CHANGED`，要求重新预览。旧合同不带该字段时行为保持兼容。没有新增源码质量判断、语义门禁或分析步骤。

跨仓库集成回归在 dsh-pangea 的 `tests/source-scope-engine.test.mjs`，由 `PANGEA_TEST_PYTHON` 和 `PANGEA_AGENT_ROOT` 指向此版本运行时；验证中文与逗号路径、整仓、重叠选择、忽略目录、0 命中、越界、读取故障、确认后变化，以及预览与真实 Run 冻结的完整文件集合一致。


## 按需追查关联源码仓

使用 `behavior-test-v2` 和 `repository-local-v1` 时，可以给单个主仓附加已登记的只读关联仓。下面是请求中与仓库选择有关的字段。

```json
{
  "repository": "controller",
  "source_scope": ["power"],
  "related_repositories": ["services", "driver"],
  "source_investigation_policy": "repository-local-v1"
}
```

预览、`expected_scope_revision` 和分析主责只对应 `controller/power`。其他仓库无需存在同名目录。关联仓登记在 `inputs/source-investigation.json`，不会触发全仓复制。选中测试工具目录只授予该目录的参考权限。

规划或分析时，使用当前任务的绑定参数调用 `source-search --query TEXT --view compact` 可按仓轮流搜索。定位到特定仓后可加 `--repo-id`。即使某页没有命中，也要检查扫描进度、过滤项、错误及下一页令牌。首次命中或读取文件时保存内容和校验值。之后的引用使用该文件的已保存版本。不同文件的首次读取时间可能不同。

规划可将已保存文件写入主仓单元的 `context_files`，如 `services:ops/service.c`。结果引用需要保留仓名、路径和行号。关联仓不增加覆盖义务，不能作为打桩修改目标。定向补充继承已保存的证据，变更分析只接受主仓文件并按需重新读取关联仓。旧任务沿用原仓库选择。
