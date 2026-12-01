# Moegal Factory Agent

使用 Pydantic AI 调用 DeepSeek 的中文多轮对话服务。React 聊天界面位于 `frontend/`，后端用 SQLite 保存会话和每轮使用的模型。

## 启动

从能读取用户环境变量 `DEEPSEEK_API_KEY` 的终端，在项目根目录运行以下命令。`uv` 会按锁文件准备 Python 依赖。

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

## 会话保存

首次读写时会自动创建项目下的 `data/moegal.sqlite3`。在 WebUI 发送首条消息后，会话立即出现在历史侧栏。临时标题取提问开头的 24 个字符。后端先保存提问和所选模型，再开始生成回复。首轮回复完成后，Flash 根据问答生成中文标题，并将新标题推送到侧栏和页头。自动命名失败时保留临时标题。

历史按最近活动排序。WebUI 逐段显示回复正文。刷新或切换会话时，后台继续生成。重新打开会话会先恢复已生成的文字，再接收后续片段。若服务进程重启导致生成中断，已保存的提问可在原处重新生成。每轮回复旁显示发送时的模型名。新标签页默认打开空白对话，同一标签页会记住当前会话、草稿及尚待确认的提交。

当前按单用户使用，所有连接共用同一份会话历史。后端使用 Pydantic AI 的 SQLite 会话存储保存模型上下文，同一会话的请求依次处理。请以单个 API 工作进程运行。云端单实例部署时，把数据库目录挂载到持久卷，并在启动后端前设置路径。下面是 PowerShell 的写法。

```powershell
$env:MOEGAL_DB_PATH = 'D:\moegal-data\moegal.sqlite3'
```

## HTTP 接口

| 方法与路径 | 用途 |
| --- | --- |
| `GET /models` | 查询默认模型和当前可选模型。 |
| `POST /chat` | 传入必填的 `message`、可选的 `model` 和 `session_id`。首轮省略会话 ID，后续使用响应中的 `session_id`。响应包含 `session_id` 和 `reply`。 |
| `PUT /sessions/{session_id}/turns/{turn_id}` | 两个 ID 均为客户端生成的 UUID。提交 `message`、可选的 `model`，新会话首轮带 `create_session: true`。落库后返回 202 和会话详情。重发相同请求可取回状态。明确重试失败轮次时，将 `attempt` 从上次值加一，初次为 1。 |
| `GET /sessions/{session_id}/events` | SSE 连接先发送含会话详情的 `snapshot`，再发送含 `turn_id` 和 `text` 的 `delta`。完成、失败和标题更新会推送新的快照。重新连接可获取最新状态。 |
| `GET /sessions` | 返回 `sessions` 数组，包含会话 ID、标题、最近活动时间和标题生成状态。 |
| `GET /sessions/{session_id}` | 返回会话摘要和按时间排列的 `turns`。每轮包含提问、已生成的正文、模型、尝试次数及 `streaming`、`completed` 或 `failed` 状态。 |
