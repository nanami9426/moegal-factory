# Moegal Factory Agent

使用 Pydantic AI 调用 DeepSeek 的中文多轮对话服务。React 聊天界面位于 `frontend/`，后端用 SQLite 保存会话和每轮使用的模型。

## 启动

在项目根目录运行以下命令。使用聊天和模型列表需要设置 `DEEPSEEK_API_KEY`，账号功能可独立使用。`uv` 会按锁文件准备 Python 依赖。

```powershell
uv run --locked --python 3.14 -m moegal_factory
```

在另一个终端启动前端。

```powershell
cd frontend
npm ci
npm run dev
```

前端开发服务器使用 5173 端口，将聊天、模型和历史请求转发到默认监听 5000 端口的后端。打开[本地聊天界面](http://127.0.0.1:5173/)或[后端接口文档](http://127.0.0.1:5000/docs)。

## 开发导航

后端从 [app.py](moegal_factory/app.py) 组装服务和路由，前端从 [main.tsx](frontend/src/main.tsx) 挂载登录和聊天页面。按要改的功能进入对应目录。

| 要改的功能 | Python 后端 | React 前端 |
| --- | --- | --- |
| 发送、重试、删除、历史与流式回复 | [chat](moegal_factory/chat/) | [chat](frontend/src/chat/) |
| Agent 提示词与每轮工具装配 | [harness](moegal_factory/harness/) | — |
| 默认模型、模型列表与选择 | [models](moegal_factory/models/) | [models](frontend/src/models/) |
| 项目、文件与归属校验 | [workspaces](moegal_factory/workspaces/) | [workspaces](frontend/src/workspaces/) |
| 注册、登录与身份校验 | [auth](moegal_factory/auth/) | [auth](frontend/src/auth/) |

### 从点击发送到显示回复

1. `ChatComposer` 把提交交给 `useChat.send`。它先把提问和轮次 ID 写入当前标签页的待发送记录，再发起 `PUT /sessions/{id}/turns/{turn_id}`。排查刷新后的重送，从这里看。[聊天协调](frontend/src/chat/use-chat.ts) · [标签页保存与恢复](frontend/src/chat/tab-state.ts) · [提交与回执匹配](frontend/src/chat/submissions.ts)
2. 后端路由把请求交给 `Sessions.submit`。服务保存提问、检查重复提交，并按会话排队调用 `ChatRun.stream`。取消任务和删除会话也由同一个 `Sessions` 实例协调。同步 `POST /chat` 从同一路由文件进入 `Sessions.reply`。[聊天路由](moegal_factory/chat/routes.py) · [会话服务](moegal_factory/chat/service.py) · [Agent 运行入口](moegal_factory/harness/run.py)
3. WebUI 订阅 `GET /sessions/{id}/events`。连接或重连先恢复快照，随后按轮次追加思考和正文增量，交给 `ChatThread` 展示。历史记录与正在生成的内容在后端合并成快照。[历史组装](moegal_factory/chat/history.py) · [SSE 输出](moegal_factory/chat/events.py) · [浏览器订阅](frontend/src/chat/use-session-stream.ts) · [消息展示](frontend/src/chat/chat-thread.tsx)

### 从 Agent 写文件到面板预览

1. 会话根据项目绑定调用 `Workspaces.open` 校验当前用户。成功后，`ChatRun.toolsets` 才为本轮装配项目文件工具。[会话绑定](moegal_factory/chat/workspace.py) · [项目归属](moegal_factory/workspaces/store.py) · [工具装配](moegal_factory/harness/run.py)
2. 模型调用 `write_file` 时，工具将相对路径、内容和预期版本交给 `WorkspaceFiles.write_file`。路径规则、版本冲突和原子写入都在文件网关处理。[文件工具](moegal_factory/workspaces/tools.py) · [文件网关](moegal_factory/workspaces/files.py)
3. 文件面板通过项目的 `/files` 和 `/file` 接口列目录、读正文，服务端重新检查项目归属后访问同一网关。[文件面板](frontend/src/workspaces/file-panel.tsx) · [项目路由](moegal_factory/workspaces/routes.py)

后端回归用例在 [tests](tests/)，浏览器用例在 [frontend/tests](frontend/tests/)，按 chat、models、workspaces 和 streaming 查找。在仓库根目录运行以下检查。

```powershell
uv run --locked python -m unittest discover -s tests
npm --prefix frontend run build
npm --prefix frontend run test:e2e
```

## 注册和登录

首次打开 WebUI 时选择「创建账号」，输入用户名和至少 8 个字符的密码。注册后直接进入聊天，侧栏底部可以退出。每个账号只能访问自己的会话，登录默认七天有效。

认证代码位于 `moegal_factory/auth/`，提供 `POST /auth/register`、`POST /auth/login`、`GET /auth/me` 和 `POST /auth/logout`。注册和登录接收 `{"username":"用户名","password":"密码"}`，成功后返回用户 ID 和用户名，客户端须保存并随请求发送登录 Cookie。退出会撤销当前 Cookie。所有模型和聊天接口都要求登录。

首次启动多用户版本时，会在同一事务中清除旧版单用户聊天历史和删除记录。新账号、登录会话和聊天数据使用 `MOEGAL_DB_PATH` 指定的 SQLite 数据库，迁移完成后的重启会保留数据。HTTPS 部署时设置 `MOEGAL_COOKIE_SECURE=1`。如果反向代理改写 Host，请将 `MOEGAL_PUBLIC_ORIGIN` 设为浏览器中的完整站点来源（协议与主机，可带端口，末尾无斜杠）。

## 项目工作区（无沙箱模式）

登录后，在侧栏「项目」旁点「创建项目」，在弹窗中填写项目名称。点项目名展开聊天列表，点项目行最右侧的方框铅笔开始该项目的新聊天。点铅笔左侧的「⋯」再选「移除项目」，确认后会永久删除该项目、项目内的所有聊天和工作区文件。侧栏顶部的「新对话」打开普通聊天，「最近」只显示普通聊天。

在新聊天页，模型左侧可以选择「普通聊天」或具体项目。切换时会保留已经输入的文字，发送第一条消息时确定聊天归属。在项目聊天中，可以让鸽酱「把角色设定保存到 `角色/主角.md`」，再从右上角的文件夹图标查看正文。同一项目的其他对话也可以继续修改这个文件。

项目的所有者与会话绑定保存在 SQLite。文件默认保存在数据库同级的 `workspaces/<用户 UUID>/<项目 UUID>/`。部署时可用 `MOEGAL_WORKSPACE_ROOT` 指向服务专用的持久目录，并同时保存数据库与工作区。删除聊天只清除对话记录。当前实现按单 API worker 运行，由文件网关管理此目录的写入。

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

服务启动时会自动创建项目下的 `data/moegal.sqlite3`。在 WebUI 发送首条消息后，会话立即出现在历史侧栏。临时标题取提问开头的 24 个字符。后端先保存提问和所选模型，再开始生成回复。首轮回复完成后，Flash 根据问答生成中文标题，并将新标题推送到侧栏和页头。自动命名失败时保留临时标题。

模型开始推理时，WebUI 展开“正在思考”，逐段显示 DeepSeek 返回的思考内容和已用秒数。正文开始输出时默认收起思考区，点击“思考过程”可以展开。手动选择的展开状态会在本轮输出期间保留。刷新时可以接着看，历史对话也可以查看已保存的思考内容。长代码块会跟随新输出滚到底部，在代码块内向上翻阅会暂停跟随，滚回底部后恢复。

历史按最近活动排序。刷新或切换会话时，后台继续生成。重新打开会话会先恢复已生成的文字，再接收后续片段。若服务进程重启导致生成中断，已保存的提问可在原处重新生成。每轮回复旁显示发送时的模型名。新标签页默认打开空白对话，同一标签页会记住当前会话、草稿及尚待确认的提交。

在侧栏对话旁点击「⋯」并选择「删除对话」，确认后会永久清除该对话的消息，并停止正在生成的回复和标题。删除当前对话后回到新对话页，其他已打开的标签页也会同步更新。

已发送的提问、模型回答和代码块都有复制图标，悬停时显示「复制」。复制回答会保留 Markdown 格式，并排除单独展示的思考内容。点击代码块右上角的图标可单独复制该段代码。流式输出时也可以复制点击时已显示的内容。

会话归属和删除记录均按登录用户校验。后端使用 Pydantic AI 的 SQLite 会话存储保存模型上下文，同一会话的请求依次处理。请以单个 API 工作进程运行。云端单实例部署时，把数据库目录挂载到持久卷，并在启动后端前设置路径。下面是 PowerShell 的写法。

```powershell
$env:MOEGAL_DB_PATH = 'D:\moegal-data\moegal.sqlite3'
```

## HTTP 接口

| 方法与路径 | 用途 |
| --- | --- |
| `GET /models` | 查询默认模型和当前可选模型。 |
| `POST /chat` | 传入必填的 `message`、可选的 `model` 和 `session_id`。首轮省略会话 ID，后续使用响应中的 `session_id`。响应包含 `session_id` 和 `reply`。 |
| `PUT /sessions/{session_id}/turns/{turn_id}` | 两个 ID 均为客户端生成的 UUID。提交 `message`、可选的 `model`，新会话首轮带 `create_session: true`。落库后返回 202 和会话详情。重发相同请求可取回状态。明确重试失败轮次时，将 `attempt` 从上次值加一，初次为 1。 |
| `GET /sessions/{session_id}/events` | SSE 连接先发送含会话详情的 `snapshot`。思考内容通过 `thinking_delta` 推送，正文通过 `delta` 推送，两者都包含 `turn_id` 和 `text`。开始推理时的快照包含本轮的 `thinking_started_at`。完成、失败和标题更新也会推送快照。重新连接可获取最新状态。会话被删除时推送 `deleted` 并关闭连接。 |
| `GET /sessions` | 返回 `sessions` 数组，包含会话 ID、标题、最近活动时间和标题生成状态。 |
| `GET /sessions/{session_id}` | 返回会话摘要和按时间排列的 `turns`。每轮包含提问、思考文本 `thinking`、回答正文 `assistant`、模型、尝试次数及 `streaming`、`completed` 或 `failed` 状态。 |
| `DELETE /sessions/{session_id}` | 删除会话并取消正在执行和排队的生成任务。成功或重复删除均返回 204。之后读取详情返回 404，重发该会话的 `PUT` 返回 410。 |
