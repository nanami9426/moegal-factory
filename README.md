# Moegal Factory Agent

使用 Pydantic AI 调用 DeepSeek 的中文多轮对话服务。`GET /models` 查询当前可用模型，`POST /chat` 发送或继续对话。

## 启动

从能读取用户环境变量 `DEEPSEEK_API_KEY` 的终端，在项目根目录运行以下命令。`uv` 会按锁文件准备 Python 依赖。

```powershell
uv run --locked --python 3.14 uvicorn moegal_factory.app:app
```

打开[本地接口文档](http://127.0.0.1:8000/docs)即可调试。服务默认监听本机的 8000 端口，请用单个工作进程运行。会话保存在内存中，重启后需要重新开始对话。
