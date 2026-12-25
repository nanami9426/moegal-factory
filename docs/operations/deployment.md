# 部署与开发验证

[项目 Wiki](../README.md)

第一次部署先准备 PostgreSQL，再启动 Harness。云端工作区需要 Filesystem。在 Windows 上可直接执行本机 PowerShell 命令。需要在云端或 WSL 执行命令时，接入 Sandbox。Harness 可以前台运行，Linux 常驻服务使用 systemd。

## 本地启动

需要 Git、Python 3.11+、uv、Node.js 22.12+ 和 npm。使用 SSH 转发时还需要 OpenSSH 客户端。部署工具按锁文件安装依赖，优先复用启动脚本的 Python 3.11–3.14，其他版本使用 uv 提供的 3.14。单独安装 Filesystem 需要 Git、Python 3.11+ 和 uv。[部署脚本](../../deploy.py) · [Filesystem 部署](../../filesystem_service/README.md)

```sh
git clone https://github.com/nanami9426/moegal-factory.git
cd moegal-factory
python deploy.py harness init
```

1. 编辑根目录生成的 `harness.toml`。填写已创建的 UTF-8 PostgreSQL 15+ 数据库连接串和[上游模型配置](#上游模型配置)。数据库账号需要能在目标库创建表。远程服务只监听回环地址时，先配置下文的 [SSH 转发](#ssh-转发)。
2. 在根目录运行 `python deploy.py harness start`。首次启动会安装依赖并构建前端。打开[默认网页](http://127.0.0.1:5000/) 或 [FastAPI 接口文档](http://127.0.0.1:5000/docs)。Linux 可将命令里的 `python` 换成 `python3`。
3. 在另一个终端运行 `python deploy.py harness status`。它检查后端 HTTP、PostgreSQL TCP 端口、已配置的 Filesystem 鉴权以及已启用的 Sandbox。要验证完整读写链路，可按[工作区验证示例](../backend/filesystem/README.md#面板和-agent-如何访问同一文件)跨轮读取云端文件。升级时同步更新 Harness、[Filesystem](../../filesystem_service/README.md) 和 [Sandbox](../../sandbox_service/README.md)，`status` 会核对两端服务是否都声明 `session_workspaces`，还会检查 Filesystem 是否支持 `workspace_files`、Sandbox 是否支持 `turn_files`。更新[容器内文件程序](../../sandbox_service/README.md#同一轮里交替执行命令和文件工具)时，需重新运行 Sandbox 安装命令构建镜像。旧服务即使返回 HTTP 200，也会提示需要更新。前台进程按 Ctrl+C 会连同它启动的 SSH 隧道一起关闭。

## 选择执行环境

登录后打开「设置 → 执行环境」。所有登录用户都能保存自己的选择，默认使用云端沙箱。普通聊天对新提问应用这一设置。新建项目可指定位置，项目中的聊天和任务始终使用项目位置。暂时不可用的环境也能选中，此时命令不可用，系统不会自动改用另一种环境。

| 环境 | 部署条件 | 怎么验证 |
| --- | --- | --- |
| 本机 Windows | 直接在 Windows 运行 Harness，确保其 `PATH` 能找到 `pwsh.exe` 或 `powershell.exe`。无需另启 Worker。 | 请 Agent 执行 `Get-Location`，对照命令卡片的环境和本机目录。 |
| 云端沙箱 | 按[沙箱部署说明](../../sandbox_service/README.md)在 Linux 或 WSL 运行 Sandbox，配置 `[sandbox]` 后重启 Harness。 | 请 Agent 执行 `pwd`，确认命令在沙箱中使用 Bash。 |

**本机 Windows 指运行 Harness 的电脑。** 使用浏览器访问 Linux 上的 Harness 时，无法由此调用浏览器所在电脑的 PowerShell。本机命令没有沙箱隔离，所有登录用户都能以 Harness 的 Windows 系统账号权限访问和修改本机文件、调用已安装的软件和硬件。请只向可信用户提供这台 Windows 上的服务。将云端沙箱设为默认值不会阻止用户选择本机。

Windows 命令默认从仓库的 `.local/windows/` 下启动，项目按项目编号共享目录，普通聊天按会话分目录。工作目录只决定命令的起始位置。本机普通聊天和项目的文件工具、上传和命令都共用各自的工作目录，上传原件位于 `user_upload/`。本机与云端需要分别备份，不自动同步。[本机与云端工作区](../backend/filesystem/README.md#本机与云端工作区) · [本机命令运行时](../../moegal_factory/runtime/powershell.py) · [偏好接口和可用性](../backend/sessions.md#执行环境偏好)

## 配置位置

`init` 按模板创建本机配置，重复执行会保留已有文件。配置和私钥位于当前克隆，Git 跟踪示例模板。各服务独立管理配置与虚拟环境。[Harness 配置模板](../../harness.example.toml)

| 位置 | 要填写的内容 |
| --- | --- |
| `harness.toml` 的 `[server]` | 网页与 API 的监听主机和端口、对外站点来源 `public_origin`、HTTPS Cookie 开关 `secure_cookie`。 |
| `[database]` | `dsn` 连接正式库，`test_dsn` 用于独立测试库。连接串中的密码按 URL 规则编码。 |
| `[filesystem]` | 云端工作区和上传需要配置 `url` 及与网关一致的 `token`。只用 Windows 工作区时可省略整段或将令牌留空。此时启动、状态检查和 SSH 转发都会跳过云端文件服务。 |
| `[model]` | 全局默认模型；每个 `[model.供应商名称]` 填 API 根地址和 Key。 |
| `[sandbox]` | `enabled` 控制云端沙箱连接，`url` 和 `token` 指向内部沙箱协调器。关闭后仍可[回查已保存的任务结果](../backend/agent/tasks.md#执行器与历史记录)。 |
| `[native]` | `workspace_root` 指定 Windows 工作区根目录，`timeout_seconds` 和 `max_concurrency` 控制后台 PowerShell 命令的时限和并发数。 |
| `[mcp.servers.服务名]` | 可选。按执行环境接入本机 stdio 或 Streamable HTTP 服务。工具发现、后台任务、文件参数与升级步骤见 [MCP 配置与验证](../backend/agent/mcp.md)。 |
| `[ssh]`、`.local/ssh/` | SSH 主机、账号、各服务的远端端口、转发私钥和可信主机公钥。 |
| `filesystem_service/filesystem.toml` | 文件网关的监听地址、令牌和外部工作区绝对路径。[部署与验收](../../filesystem_service/README.md) |
| `sandbox_service/sandbox.toml` | OpenSandbox 协调器、认证、镜像、运行账号、项目卷和配额。[安装与运维](../../sandbox_service/README.md) |

升级 Harness 时，[启动初始化](../../moegal_factory/database.py) 会创建账号偏好表 `user_execution_preferences`，并给已有的 `moegal_jobs` 表补充任务类型、执行器标识、参数和执行环境列。历史本机任务回填为 Windows，其余旧任务回填为云端。旧项目和旧上传记录默认标为云端，原件不搬迁。升级前在 Windows 命令目录内单独生成的文件会保留在原路径，不自动导入项目。旧沙箱命令沿用原来的沙箱和任务编号。记录中的 `sandbox` 对应当前配置的节点地址。切换节点前应等在途任务结束，避免未确认的提交在另一份节点队列中重复执行。

## 上游模型配置

Harness 按配置表名称选择上游接口，名称不区分大小写。网页模型选择还需要各上游提供 `/models`。目录可能包含非聊天模型，使用 Agent 时请选择支持对应接口、流式回复和函数调用的模型。

| 配置表 | 请求路径 | 示例 |
| --- | --- | --- |
| `[model.OpenAI]` | `/responses` | `openai::gpt-6.3-astra`、`openai::gpt-6.1-sol` |
| `[model.DeepSeek]` | `/chat/completions` | `deepseek::deepseek-flash` |
| 其他名称，如 `[model.Gateway]` | `/chat/completions` | `gateway::your-model-id` |

已有 OpenAI 配置会直接使用 Responses API，失败时不会回退到 Chat Completions。若 `[model.OpenAI]` 指向只提供 Chat Completions 的第三方网关，请为网关使用独立的供应商名称，并同步调整默认模型。已有会话中的供应商 ID 不会自动改写。

在 `harness.toml` 为每个供应商写一个命名表，只填地址和 Key。默认模型用于缺省聊天和生成会话标题：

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

Harness 运行在 ECS 宿主机或其他能够直连服务的主机时，可设置 `ssh.enabled = false` 并填写直接可达的地址。访问仅监听远端回环地址的服务时，可使用以下转发配置。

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

把仓库放在运行账号可以遍历的位置，例如 `/opt/moegal_factory`。用管理员账号初始化并填写 `harness.toml` 后执行以下命令。

```sh
sudo python3 deploy.py harness install
sudo python3 deploy.py harness status
journalctl -u moegal-harness -n 50
```

安装器创建 `moegal-harness` 运行账号、构建网页、安装并启用 systemd 单元。网页和 API 共用 `server.port`。提供 HTTPS 时，反向代理应把站点流量（含 SSE 流）转给该端口，`server.public_origin` 填浏览器访问的完整来源（协议、主机及可选端口，末尾无斜杠），并启用 `server.secure_cookie`。修改配置后执行 `sudo systemctl restart moegal-harness`。更新代码可执行 `git pull --ff-only` 后重新运行 `install`。

## 开发验证

在 `harness.toml` 的 `database.test_dsn` 填写一个**独立于正式库**的测试数据库，测试账号需要建 schema 权限。后端测试和连接真实后端的浏览器用例会在该数据库创建并清理各自的 schema。依赖 SSH 时先保持 Harness 运行，以提供转发端口。[测试服务夹具](../../tests/services.py) · [浏览器后端夹具](../../frontend/tests/streaming_backend.py)

在仓库根目录执行下列检查。前端依赖由首次启动安装，也可先执行 `npm --prefix frontend ci`。首次运行浏览器用例时，如本机缺少 Playwright 的 Chromium，在 `frontend/` 内执行 `npx playwright install chromium`。

```sh
uv run --locked python -m unittest discover -s tests
npm --prefix frontend run build
npm --prefix frontend run test:e2e
```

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
