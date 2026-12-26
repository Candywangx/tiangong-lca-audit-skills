# 快速上手（10 分钟）

面向第一次接触本项目、且已拿到全部 `.env` 配置的人。

## 这个项目做什么

对天工平台的 LCA 数据集做审核，两个层面：

1. **数据和 source 原文是否一致**——要真的读文献原文（含附表/SI）判断，不是字符串匹配。
2. **数据是否符合审核规则**——要理解规则后判断，不是跑一遍正则。

程序负责拉数据、备证据、聚合结论、写平台草稿；**语义判断由 AI Agent（或你自己）完成并落盘**。所有平台写操作默认 dry-run，只保存草稿，不会提交、通过或驳回任何任务。

## 0. 一次性准备

从本仓库根目录执行。已有 `.env` 时保留原配置；只有首次创建时才复制示例：

```bash
if [ ! -e .env ]; then
  cp .env.example .env
fi
# 首次创建后填写 key/账号，保持 TIANGONG_API_ALLOW_WRITES=false
npm install            # TIDAS 结构校验需要
uv run python -m tiangong_audit.cli check   # 本地合约自检，不验证在线连接
```

命令都用 `uv run`，依赖会自动装好。更换 Agent 时先按
[环境启动与验证](environment.md#更换-agent-后的启动与验证)检查配置和平台连接，再进入审核。

## 1. 找一条要审的任务

```bash
uv run python -m tiangong_audit.cli fetch-tasks \
  --role admin --status unassigned \
  --output cases/queues/unassigned.latest.json
```

从输出 JSON 里挑一条，记下它的 `id`（下文叫 `<review_id>`）。已经知道 `review_id` 就跳过这步。

## 2. 一条命令拉齐审核证据

```bash
uv run python -m tiangong_audit.cli intake-review \
  --review-id "<review_id>" --account-role admin
```

产物都在 `cases/active/<review_id>/`：

```text
snapshots/dataset.raw.json        被审数据原文
precheck/precheck.md              程序确定性预检（不是最终结论）
precheck/fields.json               按原始字段位置展开的内容核查线索
precheck/flow-reuse.json           新流检索、可见版本与属性对照
agent-review/flow-decisions.template.json   新建理由与候选复核底稿
sources/source-*/extracted.md     source 文献正式抽取文本
sources/source-*/parsing/         完整解析证据包与溯源记录
source-checks/claims.json         待核验字段清单
agent-review/agent-findings.template.json   必审规则待复核清单
```

独立流及其他配套对象也可以用 `intake-review` 取证，仅生成适用字段及流审核材料。首次遇到待查流时会分页读取开放与商业目录的名称索引。批量调用可共享本批次的 `FlowLibrary`。同义词补查与复核稿格式见[输入契约](../skill/tiangong-lca-audit/references/input-contract.md#字段和流的证据)。

只想离线查看字段覆盖时可执行下列命令。输入应为一个原始 TIDAS 对象或平台行。可以重复添加 `--classification-term`，按产品、工艺和上位词补查 CFIA 分类。离线命令不查询平台流库，也不提供完整审核结论。

```bash
uv run python -m tiangong_audit.cli check-fields --input "cases/active/<review_id>/snapshots/dataset.raw.json" --output cases/fields.json
```

`check-rules` 和 `audit` 读取原始过程时也会在预检 JSON 中提供 `field_review`。平台取证并填写逐流决定后，可独立验证快照、版本和复核范围。此命令不联网，也不判定专业可替换性。

```bash
uv run python -m tiangong_audit.cli check-flow-decisions --case-root "cases/active/<review_id>"
```

## 3. 完成两项语义判断（核心步骤）

最简单的做法：在本仓库启动 Claude（或其他接入了 `skill/tiangong-lca-audit` 的
Agent），直接说"审核 `<review_id>`"，它会按 SKILL.md 完成下面两件事。手工做也可以：

**a) 读原文核对** → 写 `source-checks/checks.json`

逐条对照 `claims.json` 和 `sources/*/extracted.md` 原文，每个字段给出
`matched / conflict / ambiguous / not_found`，带摘录和页码。
PDF、Office、图片和复杂表格先用 `skill/document-granular-decompose` 做默认 advanced 高保真解析，再回填证据包。
小 source 同步；长文档加 `--async`，需要独立图片描述时选图片增强模式。模式、恢复和配置见
[解析合同](../skill/document-granular-decompose/references/request-response.md)及其[环境说明](../skill/document-granular-decompose/references/env.md)。
从仓库根目录运行，通过 `--env-file .env` 将解析服务变量加载到脚本进程：

```bash
uv run --env-file .env python skill/document-granular-decompose/scripts/mineru_fulltext_extract.py \
  --file /path/to/source.pdf \
  --output-dir "cases/active/<review_id>/sources/source-001/parser-output"

uv run python -m tiangong_audit.cli source attach-extraction \
  --review-id "<review_id>" --source-dir source-001 \
  --extracted-text "cases/active/<review_id>/sources/source-001/parser-output/extracted.md" \
  --extraction-dir "cases/active/<review_id>/sources/source-001/parser-output"
```

回填将完整包导入 source 的 `parsing/` 并更新 manifest。核验使用页/块标注的 `extracted.md` 和原文；
图片描述为模型生成内容，不能作为逐字引文，`pypdf` 文本也不能作为这些 source 的唯一最终证据。

**b) 理解规则后判断** → 写 `agent-review/agent-findings.json`

将 `agent-findings.template.json` 另存为 `agent-findings.json` 后填写（或用 `agent-findings template` 重新生成）。
逐项填写天工和 ILCD 两层执行底稿，参见[输入契约](../skill/tiangong-lca-audit/references/input-contract.md#逐项执行底稿)。每个条件需要筛查依据，每个对象保留分步判断。写完校验并核对报告中的程序检查与缺口。

```bash
uv run python -m tiangong_audit.cli agent-findings validate --review-id "<review_id>"
```

## 4. 生成正式审核报告

```bash
uv run python -m tiangong_audit.cli semantic-review \
  --review-id "<review_id>" --batch-id "<batch-id>"
```

看 `cases/active/<review_id>/reports/semantic-review.md`：两层结论（source 一致性 /
规则符合性）+ 综合结论。第 3 步没做完时报告也能生成，但结论最高只会是
"需人工确认"，不会自动"通过"。

## 5. 人工确认后，把建议存成平台草稿（可选）

自己读完报告、认可结论之后才做这步。两条路都**只保存草稿**：

```bash
# 结论是"不通过"：把退回意见存为平台草稿（先不加 --execute 看 dry-run）
uv run python -m tiangong_audit.cli save-result-draft \
  --result cases/active/<review_id>/reports/audit-result.platform.json --execute

# 结论是"通过"且人工确认：生成通过报告草稿
uv run python -m tiangong_audit.cli process-pass-flow \
  --review-id "<review_id>" --batch-id "<batch-id>" --execute
```

## 常用查询

```bash
uv run python -m tiangong_audit.cli case status "<review_id>"   # 单条进度
uv run python -m tiangong_audit.cli case coverage \
  --queue cases/queues/unassigned.latest.json                    # 哪条审了哪条没审
```

## 安全底线

- `.env` 和 `cases/` 里的内容不提交、不外传。
- 一切写平台的命令默认 dry-run；真正提交审核意见的 `submit-result` 需要额外确认短语，日常不要用。

更完整的说明见 [README.md](../README.md)、[docs/workflow.md](workflow.md) 和 [docs/architecture.md](architecture.md)。
