# Environment

## 首版必需

- Python 3.11+
- Git

## 推荐

- `uv`：Python 项目管理。
- `pytest`：规则回归测试，通过 `uv run --extra dev pytest` 使用。

## 平台接入可选

- `TIANGONG_SUPABASE_URL`：天工平台使用的 Supabase 地址。
- `TIANGONG_SUPABASE_ANON_KEY`：平台公开的 publishable key。
- `TIANGONG_ADMIN_ACCESS_TOKEN`、`TIANGONG_ADMIN_EMAIL`、`TIANGONG_ADMIN_PASSWORD`：
  审核管理员账号配置，用于查看待审核数据、读取管理员队列、执行日常只读 intake，
  以及在人工确认后保存驳回/退回建议草稿。
  邮箱填写平台分配的管理员账号。`ACCESS_TOKEN` 可填写从网页复制的临时通行证。
- `TIANGONG_MEMBER_ACCESS_TOKEN`、`TIANGONG_MEMBER_EMAIL`、`TIANGONG_MEMBER_PASSWORD`：
  审核员账号配置，用于写回/提交相关动作需要审核员身份的场景，以及在人工确认后保存通过报告/验证审查草稿。
  邮箱填写平台分配的审核员账号。`ACCESS_TOKEN` 可填写从网页复制的临时通行证。
- `TIANGONG_API_ALLOW_WRITES`：默认必须为 `false`。
- `UNSTRUCTURED_API_BASE_URL`、`UNSTRUCTURED_AUTH_TOKEN`：项目内
  `skill/document-granular-decompose` 的配置，用于对 source PDF、Office、图片和复杂表格材料执行
  高保真解析，默认使用 advanced parse；需要独立图片描述时才启用图片增强。
- `UNSTRUCTURED_PROVIDER`、`UNSTRUCTURED_MODEL`：可选的 `skill/document-granular-decompose`
  独立图片模型路由覆盖；默认 parse 忽略这两个环境变量，解析质量由 CLI 的 tier 选择。
- 审核管理员和审核员账号权限。

从 `.env.example` 复制出本地 `.env` 后填写配置，审核 Runtime 客户端会自动读取当前目录中的
`.env`。直接运行解析 Skill 脚本时须把变量导出到进程环境；脚本本身不自动加载 `.env`。账号、token、API key 和 `.env` 不得提交到仓库，也不得粘贴到聊天或案件
记录。

## 更换 Agent 后的启动与验证

先将工作目录切到本仓库根目录，再执行命令。平台客户端加载的是 `Path.cwd() / ".env"`，
不会自动寻找相邻仓库的配置；进程中已有的同名环境变量优先，即使它是空值。
`uv run` 使用本项目依赖环境，`.env` 则提供平台和解析服务配置，两者不可互相替代。
已有 `.env` 时不要再次用 `.env.example` 覆盖。新克隆、worktree 或换电脑不会通过 Git
获得被忽略的 `.env`，需要单独安全配置；不要将凭据写进聊天、命令参数或文档。

本地合约自检与实际平台连接分开验证：

```bash
uv run python -m tiangong_audit.cli check
uv run python -m tiangong_audit.cli fetch-tasks \
  --role admin --status unassigned --page-size 1 \
  --output cases/queues/environment-check.json
```

第二条只读平台，将队列保存在被忽略的 `cases/`。成功返回空队列也代表请求成功，
不代表存在可审核任务。`check` 不检查账号、网络或解析服务，不能据此宣布在线审核可用。
如连接失败，先只检查配置项是否存在、当前目录和进程环境是否覆盖配置，不输出配置值。
`Missing platform configuration` 表示缺少配置；登录失败或网络错误应分别排查，不能作为数据审核结论。

独立解析脚本不自动加载 `.env`。在本仓库中用 `uv` 显式加载，避免依赖上一个 Agent 的 shell：

```bash
uv run --env-file .env python skill/document-granular-decompose/scripts/mineru_fulltext_extract.py \
  --file /path/to/source.pdf \
  --output-dir "cases/active/<review_id>/sources/source-001/parser-output"
```

`UNSTRUCTURED_API_BASE_URL` 推荐填写服务根地址（保留必要的反向代理前缀），
使默认模式为普通解析；历史完整 `/mineru_with_images` 地址会推断为图片增强模式。
该命令会读取服务实时 OpenAPI 并执行默认 advanced 解析；只有实际产出证据包后才算解析验证成功。

## 解析与认证细节

解析 Skill 保持自包含的 Python 标准库实现，需要 POSIX 文件锁（`fcntl`），不需要安装审核 Runtime 或额外 HTTP 包，也不新增必填环境变量。
小 source 可同步处理，长文档和图片增强优先异步。部署须提供所选模式对应的 worker；新提交必须能读取实际 OpenAPI，不能用离线快照绕过。
配置细节见 [解析环境说明](../skill/document-granular-decompose/references/env.md)，API 参数、格式、输出和恢复合同统一见
[request-response.md](../skill/document-granular-decompose/references/request-response.md)。

每个账号都支持两种认证方式并可同时配置：

```env
TIANGONG_ADMIN_ACCESS_TOKEN=<主账号网页临时通行证，可留空>
TIANGONG_ADMIN_EMAIL=<admin-email>
TIANGONG_ADMIN_PASSWORD=...
TIANGONG_MEMBER_ACCESS_TOKEN=<副账号网页临时通行证，可留空>
TIANGONG_MEMBER_EMAIL=<reviewer-email>
TIANGONG_MEMBER_PASSWORD=...
UNSTRUCTURED_API_BASE_URL=https://your-unstructured-host:7770
UNSTRUCTURED_AUTH_TOKEN=...
```

客户端会优先使用对应账号的 `ACCESS_TOKEN`。`reject` 是驳回草稿语义角色，默认使用
`admin` 账号凭据；`pass` 是通过草稿语义角色，默认使用 `member` 账号凭据。未填写令牌，或令牌失效并收到 HTTP 401 /
403 `bad_jwt` 时，如果已填写该账号的邮箱和密码，客户端会自动登录、获取新令牌并把
原请求重试一次。该逻辑同时覆盖 Supabase REST/RPC 和 `external_docs` storage 下载；
因此日常审核不需要从浏览器 DevTools 复制 `Authorization: Bearer ...`。

命令行可显式选择登录账号。账号角色含义：

| 账号角色 | 用途 |
| --- | --- |
| `admin` | 查看待审核数据、读取管理员队列和日常只读 `intake-review` |
| `member` | 审核员账号；只在写回/提交相关动作需要审核员身份时使用 |
| `reject` | 驳回/退回草稿语义角色，默认使用 `admin` 凭据，不提交 |
| `pass` | 通过报告草稿语义角色，默认使用 `member` 凭据，不提交 |

`fetch-tasks --role admin` 默认使用 `admin` 账号；`fetch-tasks --role member` 仅用于调试
审核员队列。查看待审核数据、`fetch-dataset` 和 `intake-review` 统一使用
`--account-role admin`。`save-result-draft` 会按结果结论自动选择 `reject` 或 `pass`；`process-pass-flow`
和 `model-pass-flow` 默认使用 `pass` 语义角色。

建议为程序创建权限受限的审核专用账号，不要使用个人主账号。自动登录不会自动开启
写操作，`TIANGONG_API_ALLOW_WRITES=false` 仍然生效。

推荐平台取数入口：

```bash
uv run python -m tiangong_audit.cli intake-review \
  --review-id "<review_id>" \
  --account-role admin \
  --batch-id "<batch-id>"
```

该命令只读平台数据，会拉取 review 任务和数据集，追踪 source dataset 到
`external_docs`，下载 source 文档；复杂 PDF/Office/图片材料应交给
`skill/document-granular-decompose` 抽取全文，并标记需追踪的 Supplementary Table、appendix 或 source table，
生成 `source-checks/claims.json`，并统一保存到 `cases/`。

本地完整验证命令：

```bash
PYTHONPATH=src uv run python -m tiangong_audit.cli check
PYTHONPATH=src uv run --extra dev pytest
```
