# 部署与开发验证

[项目 Wiki](../README.md)

同一份 Python 源码可以启动两个独立的 Harness。只用本机时无需部署云端。需要云端持续执行任务时，云端也要有自己的数据库、模型和调度进程。[系统架构](../architecture.md) · [部署入口](../../deploy.py)

## 本地启动

准备 Git、Python 3.11+、uv、Node.js 22.12+ 和 npm。在仓库根目录操作。部署脚本按锁文件安装依赖，优先使用当前 Python 3.11–3.14，其他版本使用 uv 提供的 3.14。

```powershell
python deploy.py harness init --mode local
```

编辑 `harness.local.toml`，填写[上游模型配置](#上游模型配置)。本机使用 Python 自带的 SQLite，首次启动会建库。仅使用本机时无需启动 WSL、PostgreSQL、Filesystem 或 Sandbox。`runtime.cloud_url` 留空时，前端也不会尝试连接云端。

```toml
[runtime]
mode = "local"
cloud_url = ""
web = true

[database]
path = ""
```

默认文件为 `%LOCALAPPDATA%\MoegalFactory\database\moegal.db`。要换目录，可将 `path` 写成 `'D:\MoegalData\moegal.db'`，相对路径按仓库根目录解析。使用本地磁盘，避免网络共享目录。普通项目和附件原件仍保存在 `native.workspace_root`，示例为 `.local/local-workspaces/`。

旧版 `harness.local.toml` 再次执行 `init` 时不会被覆盖。请移除 `[database]` 中的 `dsn` 和 `test_dsn`，改用上面的 `path`。本机从新身份和新库开始，旧 PostgreSQL 库和工作区不导入、不删除。

```powershell
python deploy.py harness start --mode local
```

打开[本机工作台](http://127.0.0.1:5000/)。另开终端运行 `python deploy.py harness status --mode local`，核对端口、SQLite 路径、归属和 WAL 日志模式。该检查不会尝试连接 PostgreSQL。用 `Ctrl+C` 关闭前台进程，关闭网页不会终止运行中的 Harness。

Windows 也可以让[桌面工作台](desktop.md)管理本机服务。准备好上述配置后运行 `python deploy.py desktop start`。如果已经用终端启动了本机 Harness，可以从桌面状态页选择「连接现有服务」。只提供 API 的调试服务可接入 `python deploy.py desktop dev --external-backend`。

## 双库与云端启动

| 配置文件 | 运行位置 | 数据库 | 默认端口 |
| --- | --- | --- | --- |
| `harness.local.toml` | Windows | 本地 SQLite 文件 | 5000 |
| `harness.cloud.toml` | WSL 或 Linux | `postgresql://moegal_cloud:密码@127.0.0.1:5432/moegal_cloud` | 5100 |

需要云端时，准备 UTF-8 PostgreSQL 15+ 业务库，账号须有建表权限。以下示例在空环境中由数据库管理员通过 `psql` 执行一次。

```sql
CREATE ROLE moegal_cloud LOGIN;
\password moegal_cloud
CREATE DATABASE moegal_cloud OWNER moegal_cloud ENCODING 'UTF8';
```

每个业务库只允许一个调度进程。SQLite 在本机通过文件锁取得调度权。PostgreSQL 在初始化和恢复任务前检查 `moegal_runtime` 和调度锁，连接中断后会重新申请。[存储与验证](../backend/storage.md)

在 Linux 终端中运行以下命令。

```sh
python3 deploy.py harness init --mode cloud
# 填写 harness.cloud.toml 后启动
python3 deploy.py harness start --mode cloud
```

- 云端单独配置模型和默认模型。没有可用模型时能读取已有数据，无法调用 Agent 或自动续答。
- 云端文件和上传需要 [Filesystem](../../filesystem_service/README.md)，Bash 命令另需 [Sandbox](../../sandbox_service/README.md)。仅云端配置持有节点令牌。另开终端执行 `python3 deploy.py harness status --mode cloud` 验证节点鉴权和能力。
- 云端模板设置 `web = false`，仅启动 API，无需构建前端。要直接提供云端网页，安装 Node.js 和 npm，设置 `web = true` 后再启动。
- 本机在 `[runtime]` 下填 `cloud_url = "http://127.0.0.1:5100"` 并重启。远程地址使用 HTTPS 站点根地址。客户端只访问云端 Harness，数据库及文件和沙箱节点不需要暴露给浏览器。
- 在 WSL 的 `/mnt/` 目录启动时，脚本将 Python 环境放在 `~/.local/share/moegal-factory/cloud-venv`，与 Windows 的 `.venv` 分开。关闭 WSL 后模拟云端会离线，Windows 本机库仍能启动和读写。

## 选择执行环境

打开[聊天页](../frontend/chat.md#选择执行环境)，新建普通聊天时在右上角选位置，验证「设置 → 执行环境」中的选项同步更新。创建项目时仍在创建窗口里确认位置。选择云端时若尚未登录，按提示登录。已创建的聊天按所属服务执行，任一端不可用时不会改派。

| 服务 | 验证方法 |
| --- | --- |
| 本机 | 请 Agent 运行 `Get-Location`，核对本机工作区。PowerShell 使用运行 Harness 的系统账号权限，工作目录不提供沙箱隔离。 |
| 云端 | 请 Agent 运行 `pwd`，核对沙箱内的 `/workspace`。提交后台任务后关闭本机 Harness，保持云端运行，再次登录可查看结果和自动续答。 |
| 断开云端 | 将本机 `runtime.cloud_url` 留空并重启本机 Harness，无需启动 WSL。打开原本机项目，验证聊天历史、上传和命令可用。 |

## 分开调试

开发时可在两个终端分别执行 `python deploy.py harness start --mode local --api-only` 与 `npm --prefix frontend run dev`。打开 `http://127.0.0.1:5173`，Vite 将 API 和事件流转发到 5000。Python 断点调试可用 `uv run --locked python -m moegal_factory --mode local --api-only`。同一实例只启动一次。用 `--config 文件路径` 可给 Python 模块入口指定独立配置。

## 配置位置

`init` 保留已存在的配置。省略 `--mode` 时，[配置入口](../../moegal_factory/profiles.py)依次检查 `harness.local.toml`、`harness.toml` 和 `harness.cloud.toml`。旧版无 `[runtime]` 的配置仍可使用原有登录、按账号切换环境和单库行为。新部署请明确选择模式。[本机模板](../../harness.example.toml) · [云端模板](../../harness.cloud.example.toml)

| 位置 | 要填写的内容 |
| --- | --- |
| `[runtime]` | `mode` 固定为 `local` 或 `cloud`。`web` 控制网页构建与托管。可选的 `cloud_url` 只用于本机。 |
| `[server]` | 网页与 API 的监听主机和端口、对外站点来源 `public_origin`、HTTPS Cookie 开关 `secure_cookie`。 |
| `[database]` | 本机使用 `path` 指定 SQLite 文件。云端和旧部署使用 `dsn` 连接 PostgreSQL，`test_dsn` 用于隔离测试，密码按 URL 规则编码。 |
| `[filesystem]` | 云端工作区和上传需要配置 `url` 及与网关一致的 `token`。只用 Windows 工作区时可省略整段或将令牌留空。此时启动、状态检查和 SSH 转发都会跳过云端文件服务。 |
| `[model]` | 全局默认模型；每个 `[model.供应商名称]` 填 API 根地址和 Key。 |
| `[sandbox]` | `enabled` 控制云端沙箱连接，`url` 和 `token` 指向内部沙箱协调器。关闭后仍可[回查已保存的任务结果](../backend/agent/tasks.md#执行器与历史记录)。 |
| `[native]` | `workspace_root` 指定 Windows 工作区根目录，`timeout_seconds` 和 `max_concurrency` 控制后台 PowerShell 命令的时限和并发数。 |
| `[mcp.servers.服务名]` | 可选。按执行环境接入本机 stdio 或 Streamable HTTP 服务。工具发现、后台任务、文件参数与升级步骤见 [MCP 配置与验证](../backend/agent/mcp.md)。 |
| `[ssh]`、`.local/ssh/` | SSH 主机、账号、各服务的远端端口、转发私钥和可信主机公钥。 |
| `filesystem_service/filesystem.toml` | 文件网关的监听地址、令牌和外部工作区绝对路径。[部署与验收](../../filesystem_service/README.md) |
| `sandbox_service/sandbox.toml` | OpenSandbox 协调器、认证、镜像、运行账号、项目卷和配额。[安装与运维](../../sandbox_service/README.md) |

升级旧版单库 Harness 时，[启动初始化](../../moegal_factory/storage/postgres.py) 会创建账号偏好表 `user_execution_preferences`，并给已有的 `moegal_jobs` 表补充任务类型、执行器标识、参数和执行环境列。历史本机任务回填为 Windows，其余旧任务回填为云端。旧项目和旧上传记录默认标为云端，原件不搬迁。升级前在 Windows 命令目录内单独生成的文件会保留在原路径，不自动导入项目。旧沙箱命令沿用原来的沙箱和任务编号。记录中的 `sandbox` 对应当前配置的节点地址。切换节点前应等在途任务结束，避免未确认的提交在另一份节点队列中重复执行。

## 上游模型配置

Harness 按配置表名称选择上游接口，名称不区分大小写。网页模型选择还需要各上游提供 `/models`。目录可能包含非聊天模型，使用 Agent 时请选择支持对应接口、流式回复和函数调用的模型。

| 配置表 | 请求路径 | 示例 |
| --- | --- | --- |
| `[model.OpenAI]` | `/responses` | `openai::gpt-6.3-astra`、`openai::gpt-6.1-sol` |
| `[model.DeepSeek]` | `/chat/completions` | `deepseek::deepseek-flash` |
| 其他名称，如 `[model.Gateway]` | `/chat/completions` | `gateway::your-model-id` |

已有 OpenAI 配置会直接使用 Responses API，失败时不会回退到 Chat Completions。若 `[model.OpenAI]` 指向只提供 Chat Completions 的第三方网关，请为网关使用独立的供应商名称，并同步调整默认模型。已有会话中的供应商 ID 不会自动改写。

在对应实例的配置文件中为每个供应商写一个命名表，只填地址和 Key。默认模型用于缺省聊天和生成会话标题：

```toml
[model]
default_model = "DeepSeek::deepseek-flash"

[model.DeepSeek]
base_url = "https://api.deepseek.com"
api_key = "YOUR_DEEPSEEK_KEY"

[model.OpenAI]
base_url = "https://api.openai.com/v1"
api_key = ""
```

`base_url` 保留服务要求的 `/v1` 等前缀，不附加 `/models`、`/responses` 或 `/chat/completions`。`api_key` 只保存在服务端，留空时不启用该供应商。全部留空时其他服务仍可启动。`default_model` 格式为 `供应商名称::模型ID`，指向已启用的供应商。配置的模型不在目录中时，网页选择首个可用模型。未指定模型的直接 API 调用仍尝试配置的默认模型。

**联网费用与数据去向**　上例填入 DeepSeek 官方密钥后，重启 Harness 会自动为所有聊天模型启用[网页搜索和阅读](../backend/agent/web.md)。Harness 需能通过 HTTPS 访问 `api.deepseek.com`。搜索词和待阅读的网址会发给 DeepSeek，查询和读页分别计费，同一轮可以发起多次。中转站地址不会触发自动启用。验证时可选另一个供应商的模型，发送「搜索 Python 官方文档并阅读 TaskGroup 的说明，附来源」。

### 同时接入多个供应商

所有供应商同级。新增通用兼容服务只需追加另一个表（例如 `[model.Gateway]`），填写地址和 Key。表名使用字母、数字、下划线和连字符，不区分大小写；`OpenAI`、`DeepSeek` 自动选择对应专用适配器，其他表名使用通用 OpenAI 兼容适配器。重启后，[模型设置页](../frontend/chat.md#设置模型显示)按 OpenAI、DeepSeek、其他供应商分组展示模型。[聊天菜单](../frontend/chat.md#发送与切换模型)只展示模型短名称。

模型目录直接从各上游读取，无需维护模型清单。视觉能力优先使用上游声明的 `supports_images` 或 `input_modalities`，缺失时查 SDK 明确的能力；仍无法确认则默认允许图片输入，实际能否处理取决于上游。窗口未提供时，压缩逻辑使用 SDK 可解析的窗口或保守估算。

API 中每个模型都使用 `供应商名称的小写形式::模型ID`，调用上游时去掉前缀。表的排列顺序不影响路由。重启后选择 OpenAI 模型，发送「请用 list_uploads 查看附件」，在[对话轨迹](../frontend/trajectory.md)确认两次模型调用均使用 Responses，且工具结果可跳转到第二次请求。[模型工厂](../../moegal_factory/models/catalog.py) · [离线验证](../../tests/test_responses.py)

一个供应商的目录暂时不可用，不会阻止其他供应商的模型使用。历史、排队和后台任务仍关联原供应商，不会自动换到同名模型。删除或禁用供应商后，尚未执行的提问会标记模型不可用，需要重新选择模型；该供应商的后台任务结果仍可查看，不再自动续答。

旧配置格式不再支持，须按上述命名表填写。已有历史回复仍可查看，旧的不带供应商前缀的模型 ID 不再用于执行，需要重新选择模型。配置修改后重启 Harness，登录网页，打开模型选择器并发送一条消息；也可在接口文档中验证 `GET /models`。 [配置校验](../../moegal_factory/config.py) · [模型目录](../../moegal_factory/models/catalog.py) · [能力信息](../../moegal_factory/models/capabilities.py) · [模型回归测试](../../tests/test_models.py)

## SSH 转发

SSH 转发仅用于云端或旧部署。本机实例不使用 SSH 隧道。Harness 运行在 ECS 宿主机或其他能够直连服务的主机时，可设置 `ssh.enabled = false` 并填写直接可达的地址。访问仅监听远端回环地址的服务时，可使用以下转发配置。

| 字段 | 示例 |
| --- | --- |
| `database.dsn` 的主机和端口 | `127.0.0.1:15432` |
| `filesystem.url`（配置云端文件服务时） | `http://127.0.0.1:15001` |
| `sandbox.url` 与 `ssh.sandbox_port`（启用云端沙箱时） | `http://127.0.0.1:15002`、`5002` |
| `ssh.enabled`、`ssh.host`、`ssh.user` | `true`、ECS 主机名或 IP、`moegal-forward` |
| `ssh.port`、`ssh.database_port`、`ssh.filesystem_port` | `22`、`5432`、`5001` |

首次接入时，在仓库根目录运行 `ssh-keygen -t ed25519 -f .local/ssh/id_ed25519`。`harness init` 会创建该目录。无人值守服务使用专用密钥，私钥仅供运行账号读取。由 ECS 管理员将公钥加入专用转发账号的 `authorized_keys`，限制到所启用服务的目的端口。三个服务都启用时，公钥行前缀可用 `restrict,port-forwarding,permitopen="127.0.0.1:5432",permitopen="127.0.0.1:5001",permitopen="127.0.0.1:5002"`。管理员还应将账号限制为仅可本地转发并禁用交互会话。

从已信任的管理连接取得主机公钥（例如 `/etc/ssh/ssh_host_ed25519_key.pub`）。在 `.local/ssh/known_hosts` 写入 `主机名 ssh-ed25519 公钥内容`，非默认 SSH 端口使用 `[主机名]:端口`。Harness 启动时建立隧道，断线后重连。端口被占用、主机指纹或认证失败时，查看启动错误。[隧道实现](../../moegal_factory/tunnel.py)

## Linux 常驻部署

把仓库放在运行账号可以遍历的位置，例如 `/opt/moegal_factory`。用管理员账号初始化并填写 `harness.cloud.toml` 后执行以下命令。

```sh
sudo python3 deploy.py harness install --mode cloud
sudo python3 deploy.py harness status --mode cloud
journalctl -u moegal-harness -n 50
```

安装器创建 `moegal-harness` 运行账号、按 `runtime.web` 决定是否构建网页、安装并启用 systemd 单元。网页和 API 共用 `server.port`。提供 HTTPS 时，反向代理应把站点流量（含 SSE 流）转给该端口，`server.public_origin` 填浏览器访问的完整来源（协议、主机及可选端口，末尾无斜杠），并启用 `server.secure_cookie`。修改配置后执行 `sudo systemctl restart moegal-harness`。更新代码可执行 `git pull --ff-only` 后重新运行 `install`。

## 开发验证

仅验证 Windows 本机时，在仓库根目录执行以下命令。测试使用临时 SQLite 文件和离线模型，前端需已安装 npm 依赖和 Playwright Chromium。

```powershell
uv run --locked python -m unittest tests.test_sqlite_storage tests.test_local_sqlite
npm --prefix frontend run test:e2e -- local-sqlite.spec.ts
```

[本机浏览器测试](../../frontend/tests/local-sqlite.spec.ts)禁止测试 Harness 向外发起网络连接和创建子进程，并核对项目文件能否在刷新后预览。本机 PowerShell 任务的执行与重启续答由[独立后端测试](../../tests/test_sqlite_storage.py)验证。

运行完整测试时，在 `harness.cloud.toml`（旧部署为 `harness.toml`）的 `database.test_dsn` 填写一个**独立于正式库**的 PostgreSQL 测试库，账号需要建 schema 权限。PostgreSQL 测试会创建并清理各自的 schema。本机配置不接收 PostgreSQL 测试连接串。[测试服务夹具](../../tests/services.py) · [浏览器后端夹具](../../frontend/tests/streaming_backend.py)

在仓库根目录执行下列检查。前端依赖由首次启动安装，也可先执行 `npm --prefix frontend ci`。首次运行浏览器用例时，如本机缺少 Playwright 的 Chromium，在 `frontend/` 内执行 `npx playwright install chromium`。

```sh
uv run --locked python -m unittest discover -s tests
npm --prefix frontend run build
npm --prefix frontend run test:e2e
```

验证双端可单独执行 `uv run --locked python -m unittest tests.test_dual_runtime` 和 `npm --prefix frontend run test:e2e -- dual-runtime.spec.ts`。可选设 `MOEGAL_TEST_LARGE_MCP=1` 验证 501 MiB 文件上传、复制和分段下载，需约 1 GiB 临时空间。[双端后台测试](../../tests/test_dual_runtime.py)和[浏览器测试](../../frontend/tests/dual-runtime.spec.ts)使用临时 SQLite 文件、独立的 PostgreSQL 测试表和模拟模型。后者通过[两个真实 HTTP 端口](../../frontend/tests/dual_backend.py)验证登录、附件、跨端重试和流式回复。真实节点联调从 `harness.cloud.toml` 读取节点配置。

验证「运行命令后保存项目记忆」时，可在已配置可用沙箱和文件网关的环境中运行[同轮写入测试](../../tests/test_file_management.py)。测试使用模拟模型、独立测试库和真实执行节点，创建一次性项目，结束后移除。以下命令在 PowerShell 中运行。

```powershell
$env:MOEGAL_TEST_LIVE_SANDBOX = "1"
try {
    uv run --locked python -m unittest tests.test_file_management.FileManagementTests.test_live_memory_after_command_in_one_reply
} finally {
    Remove-Item Env:MOEGAL_TEST_LIVE_SANDBOX
}
```

要复现单一行为，可在各个[功能专题](../README.md)末尾找到对应测试。[后端用例](../../tests/) · [浏览器用例](../../frontend/tests/) · [前端命令](../../frontend/package.json)
