# Moegal Factory Agent

使用 Pydantic AI 调用 DeepSeek 的中文多轮对话服务。React 聊天界面位于 `frontend/`，后端用 SQLite 保存会话和每轮使用的模型。

## 启动

从能读取用户环境变量 `DEEPSEEK_API_KEY` 的终端，在项目根目录运行以下命令。`uv` 会按锁文件准备 Python 依赖。

```powershell
uv run --locked --python 3.14 uvicorn moegal_factory.app:app
```

在另一个终端启动前端。

```powershell
cd frontend
npm ci
npm run dev
```

前端开发服务器将聊天、模型和历史请求转发到本机的 8000 端口。打开[本地聊天界面](http://127.0.0.1:5173/)或[后端接口文档](http://127.0.0.1:8000/docs)。

## 会话保存

首次读写时会自动创建项目下的 `data/moegal.sqlite3`。首轮回复成功后，会话就出现在历史侧栏中。标题先取首条提问的开头，再由 Flash 在后台根据首轮问答生成中文标题。自动标题失败时继续使用首条提问。

历史按最近一次成功回复排序。选择会话可恢复完整问答，并沿用上轮的模型。每轮回复旁显示发送时记录的模型名。新标签页默认打开空白对话，同一标签页刷新会重新读取当前会话。草稿和当前选择保存在标签页内。

当前按单用户使用，所有连接共用同一份会话历史。后端使用 Pydantic AI 的 SQLite 会话存储保存模型上下文，同一会话的请求依次处理。请以单个 API 工作进程运行。云端单实例部署时，把数据库目录挂载到持久卷，并在启动后端前设置路径。下面是 PowerShell 的写法。

```powershell
$env:MOEGAL_DB_PATH = 'D:\moegal-data\moegal.sqlite3'
```

## HTTP 接口

| 方法与路径 | 用途 |
| --- | --- |
| `GET /models` | 查询默认模型和当前可选模型。 |
| `POST /chat` | 传入必填的 `message`、可选的 `model` 和 `session_id`。首轮省略会话 ID，后续使用响应中的 `session_id`。响应包含 `session_id` 和 `reply`。 |
| `GET /sessions` | 返回 `sessions` 数组，包含会话 ID、标题、最近回复时间和标题生成状态。 |
| `GET /sessions/{session_id}` | 返回会话 ID、标题和按时间排列的 `turns`。每轮包含 `id`、`user`、`assistant` 及带 `id` 和 `name` 的 `model`。 |
