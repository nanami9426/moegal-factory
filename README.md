# Moegal Factory Agent

使用 Pydantic AI 调用 DeepSeek 的中文多轮对话服务。React 聊天界面位于 `frontend/`，后端用 PostgreSQL 保存会话和每轮使用的模型。

## 新机部署

克隆仓库后，在仓库根目录运行 `python deploy.py <服务> <命令>`。Windows 使用 Python 3.11+，Linux 可将命令中的 `python` 换成 `python3`。启动 Harness 需要 Git、uv、Node.js 22.12+ 和 npm，SSH 模式还需要 OpenSSH 客户端。部署工具用 uv 按锁文件安装依赖，优先复用启动工具的 Python 3.11–3.14，其他版本使用 uv 提供的 3.14。安装 Filesystem 只需 Git、Python 3.11+ 和 uv。Linux 常驻服务需要 systemd。

```sh
git clone https://github.com/nanami9426/moegal-factory.git
cd moegal-factory
```

### Windows 或 Linux 本地启动 Harness

1. 运行 `python deploy.py harness init`，编辑仓库根目录生成的 `harness.toml`。
2. 填入 Filesystem 地址与服务端令牌、已创建的 UTF-8 PostgreSQL 15+ 数据库连接串。数据库账号需要能在目标库创建表。要使用聊天，填写模型密钥。远程服务仅监听回环地址时，先按下文配置 SSH。
3. 运行 `python deploy.py harness start`。首次会安装依赖并构建前端。打开 [网页](http://127.0.0.1:5000/) 或 [后端接口文档](http://127.0.0.1:5000/docs)。按 Ctrl+C 同时关闭 Harness 和它启动的 SSH 隧道。
4. 在另一个终端运行 `python deploy.py harness status` 检查后端、数据库端口和 Filesystem 鉴权。登录已有账号，打开一个项目文件，可验证完整访问链路。

### Linux 上线 Harness

将仓库克隆在专用系统账号可以遍历的路径，例如 `/opt/moegal_factory`。用管理员账号初始化并填写同一份配置，然后运行：

```sh
sudo python3 deploy.py harness install
sudo python3 deploy.py harness status
journalctl -u moegal-harness -n 50
```

工具会创建 `moegal-harness` 运行账号、构建网页、安装 systemd 单元并启用开机启动。网页和 API 共用 `server.port`。对外提供 HTTPS 时，让已有反向代理将站点流量（包括 SSE 流）转给该端口，填写 `public_origin` 并启用 `secure_cookie`。修改配置后执行 `sudo systemctl restart moegal-harness`。更新代码使用 `git pull --ff-only` 后重新执行 `install`。

### 项目配置

真实配置和私钥保存在当前克隆中，Git 只跟踪模板。重复执行 `init` 会保留已有配置。部署目录和虚拟环境随各服务独立管理。

| 配置位置 | 用途 |
|---|---|
| `harness.toml` 的 `[server]` | 网页与 API 的监听主机、端口，外部站点来源和 HTTPS Cookie 设置。 |
| `[database]` | `dsn` 连接正式库，`test_dsn` 仅在运行测试时填写，使用独立数据库。连接串中的密码按 URL 规则编码。 |
| `[filesystem]` | `url` 是 Harness 能访问的网关地址，`token` 取自服务器的 `filesystem.toml`。 |
| `[model]` 与 `[sandbox]` | `api_key` 用于 DeepSeek 聊天和模型列表。`sandbox.enabled` 启用执行工具；`url` 与 `token` 指向内部沙箱协调器。 |
| `[ssh]` 和 `.local/ssh/` | 可选隧道的 ECS 主机、登录用户、SSH 端口、各服务的远端端口，以及私钥和主机公钥。 |
| `sandbox_service/sandbox.toml` | OpenSandbox 内部端口、认证令牌、镜像、运行账号和项目卷路径。 |
| `filesystem_service/filesystem.toml` | 文件服务部署机的监听地址、服务令牌、外部工作区绝对路径。 |

模板见 [Harness 配置](harness.example.toml)。配置的查找位置由代码所在目录决定。全新安装需要提供实际凭证；更新项目代码会保留本机的真实配置。

### 连接仅监听本机的 ECS 服务

Harness 在 ECS 宿主机运行或可通过私网直接访问时，设置 `ssh.enabled = false` 并填可达的 DSN 和 URL。要从 Windows 或另一台 Linux 主机使用 SSH 转发，设置以下字段：

| 字段 | 当前部署的值 |
|---|---|
| `database.dsn` 的主机和端口 | `127.0.0.1:15432` |
| `filesystem.url` | `http://127.0.0.1:15001` |
| `sandbox.url` 与 `ssh.sandbox_port`（启用执行工具时） | `http://127.0.0.1:15002`、`5002` |
| `ssh.enabled`、`ssh.host`、`ssh.user` | `true`、ECS 的 SSH 主机名或 IP、`moegal-forward` |
| `ssh.port`、`ssh.database_port`、`ssh.filesystem_port` | `22`、`5432`、`5001` |

首次接入时，在项目内创建 `.local/ssh/`，执行 `ssh-keygen -t ed25519 -f .local/ssh/id_ed25519`。无人值守服务使用专用密钥，私钥只给运行账号读取。由 ECS 管理员将公钥加入专用转发账号的 `authorized_keys`，限制为所启用服务的目的端口，例如公钥行前缀 `restrict,port-forwarding,permitopen="127.0.0.1:5432",permitopen="127.0.0.1:5001",permitopen="127.0.0.1:5002"`。管理员还应将该账号限制为仅可本地转发并禁用交互会话。

从已信任的管理连接取得服务器的 SSH 主机公钥（如 `/etc/ssh/ssh_host_ed25519_key.pub`），在项目内的 `.local/ssh/known_hosts` 写入一行 `主机名 ssh-ed25519 公钥内容`。非默认 SSH 端口使用 `[主机名]:端口`。启动 Harness 会建立隧道；运行中断线会重连。端口已占用、主机指纹或认证失败会显示原因。

### Filesystem 和 Sandbox

- [Filesystem 新机部署、配置字段和接口验证](filesystem_service/README.md)
- [OpenSandbox 部署、挂载、配额与验证](sandbox_service/README.md)

## 开发导航

后端从 [app.py](moegal_factory/app.py) 组装服务和路由，前端从 [main.tsx](frontend/src/main.tsx) 挂载登录和聊天页面。按要改的功能进入对应目录。

| 要改的功能 | Python 后端 | React 前端 |
| --- | --- | --- |
| 发送、重试、删除、历史与流式回复 | [chat](moegal_factory/chat/) | [chat](frontend/src/chat/) |
| 修改 Agent 提示词 | [agent.py](moegal_factory/harness/agent.py) | — |
| 查看或新增模型工具、调整启用条件 | [tools.py 中的 prepare_tools](moegal_factory/harness/tools.py) | — |
| 默认模型、模型列表与选择 | [models](moegal_factory/models/) | [models](frontend/src/models/) |
| 项目、文件与归属校验 | [workspaces](moegal_factory/workspaces/) | [workspaces](frontend/src/workspaces/) |
| 注册、登录与身份校验 | [auth](moegal_factory/auth/) | [auth](frontend/src/auth/) |

### 从点击发送到显示回复

1. `ChatComposer` 把提交交给 `useChat.send`。它先把提问和轮次 ID 写入当前标签页的待发送记录，再发起 `PUT /sessions/{id}/turns/{turn_id}`。排查刷新后的重送，从这里看。[聊天协调](frontend/src/chat/use-chat.ts) · [标签页保存与恢复](frontend/src/chat/tab-state.ts) · [提交与回执匹配](frontend/src/chat/submissions.ts)
2. 后端路由把请求交给 `Sessions.submit`。服务保存提问、检查重复提交，并按会话排队调用 `ChatRun.stream`。取消任务和删除会话也由同一个 `Sessions` 实例协调。同步 `POST /chat` 从同一路由文件进入 `Sessions.reply`。[聊天路由](moegal_factory/chat/routes.py) · [会话服务](moegal_factory/chat/service.py) · [Agent 运行入口](moegal_factory/harness/run.py)
3. WebUI 订阅 `GET /sessions/{id}/events`。连接或重连先恢复快照，随后按轮次追加思考和正文增量，交给 `ChatThread` 展示。历史记录与正在生成的内容在后端合并成快照。[历史组装](moegal_factory/chat/history.py) · [SSE 输出](moegal_factory/chat/events.py) · [浏览器订阅](frontend/src/chat/use-session-stream.ts) · [消息展示](frontend/src/chat/chat-thread.tsx)

### 从 Agent 写文件到面板预览

1. 会话根据项目绑定调用 `Workspaces.open` 校验当前用户。普通回复与流式回复都调用 `prepare_tools()`，为已获授权的项目注册文件工具。启用沙箱后，Agent 可通过 `run_command` 执行短命令，通过 `submit_command` 提交后台任务，并用 `list_tasks` 查询本会话的进度。任务结束后，Harness 会在原会话中继续处理结果。`get_task_result(job_id)` 可回查本会话保存的任务结果，传入 `log_after` 可分页读取沙箱仍保留的日志。[工具装配](moegal_factory/harness/tools.py) · [沙箱和队列配置](sandbox_service/README.md)
2. 模型调用 `write_file` 时，工具将相对路径、内容和预期版本交给 `WorkspaceFiles.write_file`。路径规则、版本冲突和原子写入都在文件网关处理。[文件客户端](moegal_factory/workspaces/client.py) · [文件网关](filesystem_service/files.py)
3. 文件面板通过项目的 `/files` 和 `/file` 接口列目录、读正文，服务端重新检查项目归属后访问同一网关。[文件面板](frontend/src/workspaces/file-panel.tsx) · [项目路由](moegal_factory/workspaces/routes.py)

后端回归用例在 [tests](tests/)，浏览器用例在 [frontend/tests](frontend/tests/)，按 chat、models、workspaces 和 streaming 查找。使用具有建 schema 权限的独立 PostgreSQL 测试库，填写 `harness.toml` 的 `database.test_dsn`；启用 SSH 时先保持 Harness 运行以提供转发端口。每个用例创建并清理自己的 schema。浏览器真实后端用例使用相同设置。在仓库根目录运行以下检查。

```powershell
uv run --locked python -m unittest discover -s tests
npm --prefix frontend run build
npm --prefix frontend run test:e2e
```

## 注册和登录

首次打开 WebUI 时选择「创建账号」，输入用户名和至少 8 个字符的密码。注册后直接进入聊天，侧栏底部可以退出。每个账号只能访问自己的会话，登录默认七天有效。

认证代码位于 `moegal_factory/auth/`，提供 `POST /auth/register`、`POST /auth/login`、`GET /auth/me` 和 `POST /auth/logout`。注册和登录接收 `{"username":"用户名","password":"密码"}`，成功后返回用户 ID 和用户名，客户端须保存并随请求发送登录 Cookie。退出会撤销当前 Cookie。所有模型和聊天接口都要求登录。

账号、登录会话以及聊天和项目元数据保存在 Harness 配置指定的 PostgreSQL 数据库。HTTPS 部署时设置 `server.secure_cookie = true`。如果反向代理改写 Host，请将 `server.public_origin` 设为浏览器中的完整站点来源（协议与主机，可带端口，末尾无斜杠）。

## 项目工作区

登录后，在侧栏「项目」旁点「创建项目」，在弹窗中填写项目名称。点项目名展开聊天列表，点项目行最右侧的方框铅笔开始该项目的新聊天。点铅笔左侧的「⋯」再选「移除项目」，确认后会永久删除该项目、项目内的所有聊天和工作区文件。侧栏顶部的「新对话」打开普通聊天，「最近」只显示普通聊天。

在新聊天页，模型左侧可以选择「普通聊天」或具体项目。切换时会保留已经输入的文字，发送第一条消息时确定聊天归属。在项目聊天中，可以让鸽酱「把角色设定保存到 `角色/主角.md`」，再从右上角的文件夹图标查看正文。同一项目的其他对话也可以继续修改这个文件。

项目所有者、删除标记与会话绑定保存在 PostgreSQL。项目文件归 Filesystem 管理，存放在 `<workspace_root>/<用户 UUID>/<项目 UUID>/`。删除会话只清除聊天记录。项目创建和删除跨服务进行，Harness 保存待完成状态，并在服务可用后重试。网页重试创建时会发送同一 `Idempotency-Key`。

项目会话提供 `list_directory`、`read_file` 和 `write_file` 三个文件工具，使用项目内的相对路径。读写支持最大 256 KiB 的 UTF-8 文本。创建时 `expected_version` 为 null，修改现有文件时必须使用读取时返回的版本。文件写入成功后即可在面板中查看，即使本轮模型随后中断也会保留。

| 方法与路径 | 用途 |
| --- | --- |
| `POST /workspaces` | 发送 `{"name":"项目名"}`，创建当前用户的项目并返回项目 ID。 |
| `GET /workspaces` | 返回当前用户的项目列表。 |
| `DELETE /workspaces/{id}` | 永久删除当前用户的项目、项目聊天和工作区文件，并停止相关生成任务。成功返回 204。 |
| `GET /workspaces/{id}/files?path=…` | 列出目录，省略 path 时打开项目根目录。 |
| `GET /workspaces/{id}/file?path=…` | 预览文本，返回 path、content 和 version。 |

`POST /chat` 和 WebUI 首轮 `PUT /sessions/{id}/turns/{turn_id}` 支持可选的 `workspace_id`。后续轮次从会话恢复绑定，显式指定不同项目返回 409。会话摘要和详情返回 `workspace_id`，普通聊天为 null。项目文件工具只开放在通过所有者校验的主对话中。

## 会话保存

Harness 启动时在已配置的 UTF-8 PostgreSQL 数据库中初始化表结构。在 WebUI 发送首条消息后，会话立即出现在历史侧栏。临时标题取提问开头的 24 个字符。后端先保存提问和所选模型，再开始生成回复。首轮回复完成后，Flash 根据问答生成中文标题，并将新标题推送到侧栏和页头。自动命名失败时保留临时标题。

模型开始推理时，WebUI 展开“正在思考”，逐段显示 DeepSeek 返回的思考内容和已用秒数。正文开始输出时默认收起思考区，点击“思考过程”可以展开。手动选择的展开状态会在本轮输出期间保留。刷新时可以接着看，历史对话也可以查看已保存的思考内容。长代码块会跟随新输出滚到底部，在代码块内向上翻阅会暂停跟随，滚回底部后恢复。

模型选择器右侧的圆环显示最近一次成功回复所用的上下文比例。一轮包含多次工具调用时，取最后一次模型调用的输入和输出。鼠标悬浮、键盘聚焦或轻点圆环可查看窗口容量、缓存命中率和 Token 明细。系统提示词、工具定义和对话消息的分类用量为估算值，以 `~` 标记。切换模型后，圆环保留上次读数，直至新回复完成。模型列表的 `context_window` 和会话详情的 `context_usage` 提供这些数据。

每次向回复模型发请求前，Harness 按所选模型的窗口估算用量。达到窗口的 80%，或剩余空间不足以容纳请求指定的输出额度时，先精简旧的重复文件读取和过长的命令输出。仍有压力时，由同一模型把较早的对话整理成中文摘要。后续请求使用摘要、近期消息和当前提问。PostgreSQL 同时保存压缩检查点和原始聊天记录。圆环详情显示最近一次压缩的时间、触发方式和压缩前后的估算用量。

后台任务的终态通知离开近期消息、且接收通知的那一轮已保存最终回复后，压缩器会合并旧提交提醒，保留任务编号、状态和退出码等结果字段。失败任务额外保留标准错误末尾最多 256 个字符。Agent 可按任务编号回查原结果。

用户只记得任务描述时，Agent 可用 `search_tasks` 在当前会话按关键词、状态和创建时间查找，每页最多 5 条，再用 `get_task_result` 核对候选的输出。网页发送提问时附带浏览器的 IANA 时区。API 客户端可在聊天请求中传入 `timezone`（如 `Asia/Shanghai`），默认使用 UTC。按日期搜索包含起始日，不含结束日。

在输入框键入 `/`，点击「压缩上下文」或按 Enter 即可手动压缩。Esc 收起命令栏，`/workspace/file` 等路径可照常发送。回复生成期间提交的压缩会在该轮结束后、下一条排队消息开始前执行。API 客户端可调用 `POST /sessions/{id}/compact`，传入 UUID 格式的 `request_id` 和可选的 `model`。重试同一次操作请使用相同的 ID。

历史按最近活动排序。刷新或切换会话时，后台继续生成。重新打开会话会先恢复已生成的文字，再接收后续片段。若服务进程重启导致生成中断，已保存的提问可在原处重新生成。每轮回复旁显示发送时的模型名。

系统提示以「你是 模型名。」开头，使用上游模型的显示名，缺少显示名时使用模型 ID。上次成功回复使用 A 时，选择 B 会立刻在聊天区显示「模型已从 A 切换到 B」。发送前继续选择 C，提示会更新为 A 到 C，切回 A 则消失。发送时，界面将切换提示放在本次提问上方，服务端在提问之后向模型提供一条独立的切换记录。同一模型继续回复时，系统身份保持稳定。排队消息按发送时选定的模型运行，在开始处理时确定前一个成功回复的模型。

普通新对话从 `/` 开始，项目新对话从 `/g/{项目ID}` 开始。发送首条消息后，普通聊天的地址为 `/c/{聊天ID}`，项目聊天为 `/g/{项目ID}/c/{聊天ID}`。复制地址可在新标签页打开同一段聊天，草稿和待确认的提交由各标签页独立保存。如果链接中的项目写错，404 页面会为有权读取该聊天的账号提供正确链接。

Agent 正在回复或生成任务更新时，后续提问按提交顺序显示在输入框上方。点击「撤销」会把指定消息放回输入框并覆盖草稿，点击「删除」只取消这条消息。Harness 会在上一轮结束后自动处理队首，关闭页面后也会继续。仅有后台命令在运行时，可以直接提问或查询进度。

当前会话还有工作时，清空输入框会显示方形中止按钮。确认后，Harness 停止确认时的回复、前台命令及后台任务，并清空待发送消息。已输出的文字和执行记录会保留。实际中止工作后，用户下次提问时模型会收到中止提示。若工作已自然完成，页面只显示完成提示。

在侧栏对话旁点击「⋯」并选择「删除对话」，确认后会永久清除该对话的消息，并停止正在生成的回复和标题。删除当前对话后回到新对话页，其他已打开的标签页也会同步更新。

已发送的提问、模型回答和代码块都有复制图标，悬停时显示「复制」。复制回答会保留 Markdown 格式，并排除单独展示的思考内容。点击代码块右上角的图标可单独复制该段代码。流式输出时也可以复制点击时已显示的内容。

会话归属和删除记录均按登录用户校验。同一会话依次处理，流式事件和任务由一个 Harness worker 协调。

### 对话轨迹

在聊天右上角点击「对话轨迹」。普通聊天的入口在任务图标左侧，项目聊天的入口在文件夹左侧。面板按时间展示每轮的模型请求、工具执行和上下文注入。展开模型调用可以看上游请求与响应正文、用量、重试原因，也可以点进该请求使用的系统指令或压缩摘要。流式回复中断后可以查看已经收到的片段。后台任务的提交和结束各有记录，自动或手动压缩的详情显示检查点是否已保存。

轨迹从启用采集时开始，随会话保存在 PostgreSQL。已登录的会话所有者可通过 `GET /sessions/{id}/trajectory` 分页获取记录，通过 `GET /sessions/{id}/trajectory/{event_id}` 读取详情。增量订阅使用 `GET /sessions/{id}/trajectory/events`，支持 `Last-Event-ID` 续传。

## HTTP 接口

| 方法与路径 | 用途 |
| --- | --- |
| `GET /models` | 查询默认模型和当前可选模型。 |
| `POST /chat` | 传入必填的 `message`、可选的 `model` 和 `session_id`。首轮省略会话 ID，后续使用响应中的 `session_id`。响应包含 `session_id` 和 `reply`。 |
| `PUT /sessions/{session_id}/turns/{turn_id}` | 两个 ID 均为客户端生成的 UUID。提交 `message`、可选的 `model`，新会话首轮带 `create_session: true`。落库后返回 202 和会话详情。重发相同请求可取回状态。明确重试失败轮次时，将 `attempt` 从上次值加一，初次为 1。 |
| `GET /sessions/{session_id}/events` | SSE 连接先发送含会话详情的 `snapshot`。思考内容通过 `thinking_delta` 推送，正文通过 `delta` 推送，两者都包含 `turn_id` 和 `text`。开始推理时的快照包含本轮的 `thinking_started_at`。完成、失败和标题更新也会推送快照。重新连接可获取最新状态。会话被删除时推送 `deleted` 并关闭连接。 |
| `GET /sessions` | 返回 `sessions` 数组，包含会话 ID、标题、最近活动时间和标题生成状态。 |
| `GET /sessions/{session_id}` | 返回会话摘要、按时间排列的 `turns`、按提交顺序排列的 `queued_messages` 及最近一次成功回复用户的模型 `last_reply_model`。待发送项包含 `id`、`user` 和 `model`，开始处理后进入 `turns`。每轮包含提问、思考文本 `thinking`、回答正文 `assistant`、模型、尝试次数及 `streaming`、`completed` 或 `failed` 状态。发生模型切换时，该轮从开始处理起就在 `switched_from` 中返回原模型的 ID 和名称。 |
| `PUT /sessions/{session_id}/stops/{operation_id}` | 确认中止本会话。每次确认生成一个 UUID，重试沿用同一 ID。回执包含 `id` 和 `outcome`，会话快照的 `last_stop` 推送最终结果。`stopping` 表示等待停止，`stopped` 表示实际中止，`finished` 表示工作已结束，`queue_cleared` 表示只取消了待发送消息。 |
| `DELETE /sessions/{session_id}/queued-messages/{turn_id}` | 取消一条待发送消息。成功或重复取消返回 204，已开始处理返回 409。 |
| `DELETE /sessions/{session_id}` | 删除会话并取消正在执行和排队的生成任务。成功或重复删除均返回 204。之后读取详情返回 404，重发该会话的 `PUT` 返回 410。 |
