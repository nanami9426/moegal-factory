# Moegal Factory Agent

使用 Pydantic AI 调用 DeepSeek 的中文多轮对话服务，提供 `POST /chat` 接口。

## 启动

从能读取用户环境变量 `DEEPSEEK_API_KEY` 的终端，在项目根目录运行以下命令。`uv` 会按锁文件准备 Python 依赖。

```powershell
uv run --locked --python 3.14 uvicorn moegal_factory.app:app
```

打开[本地接口文档](http://127.0.0.1:8000/docs)即可调试。服务默认监听本机的 8000 端口，请用单个工作进程运行。会话保存在内存中，重启后需要重新开始对话。

## 用 PowerShell 连续对话

```powershell
$chatUri = 'http://127.0.0.1:8000/chat'
$jsonType = 'application/json; charset=utf-8'
$first = Invoke-RestMethod -Method Post -Uri $chatUri -ContentType $jsonType -Body '{"message":"我的角色叫小夏。请只回复记住了。"}'
$first.reply

$body = @{ session_id = $first.session_id; message = '我的角色叫什么？请只回答名字。' } | ConvertTo-Json
$next = Invoke-RestMethod -Method Post -Uri $chatUri -ContentType $jsonType -Body $body
$next.reply
```

首轮省略 `session_id` 即可创建独立会话，每次成功响应都包含 `session_id` 和 `reply`。空白消息返回 `422`，未知会话返回 `404`。模型调用失败返回 `502`，已有会话可以重发本轮消息。

## 离线测试

```powershell
uv run --locked --python 3.14 python -m unittest discover -s tests -v
```
