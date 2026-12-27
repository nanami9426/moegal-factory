# Moegal Factory Agent

鸽酱是制作游戏资产时使用的中文 Agent。基于 Pydantic AI 的 Harness 可同时接入 OpenAI Responses、DeepSeek 和其他 Chat Completions 兼容服务，提供多轮对话、项目文件、工具执行和上下文管理。

配置 DeepSeek 官方地址和密钥后，所有聊天模型都能按需[搜索和阅读公开网页](docs/frontend/chat.md#联网搜索与来源)，无需开启沙箱。搜索和读页复用同一把密钥，按 DeepSeek 独立工具接口计费。[启用条件与验证](docs/backend/agent/web.md)

## 启动本机工作台

1. 在 Windows 准备 Git、Python 3.11+、uv、Node.js 22.12+ 和 npm。为本机新建一个 UTF-8 PostgreSQL 15+ 数据库，账号需有建表权限。
2. 在仓库根目录运行 `python deploy.py harness init --mode local`。编辑生成的 `harness.local.toml`，填入 `database.dsn` 和[模型地址、密钥及默认模型](docs/operations/deployment.md#上游模型配置)。
3. 运行 `python deploy.py harness start --mode local`，打开[本机工作台](http://127.0.0.1:5000/)。首次启动会安装依赖并构建前端，网页自动进入本机身份。另开终端运行 `python deploy.py harness status --mode local` 检查服务。

本机聊天、项目、任务和偏好保存在本机实例的库里。项目文件和[聊天附件](docs/frontend/uploads.md)保存在 `native.workspace_root` 指定的目录。**PowerShell 直接使用运行 Harness 的 Windows 账号权限，没有沙箱隔离。** 本机入口只允许回环访问，请使用可信的系统账号和浏览器。模型请求仍会发送到配置的上游。

## 连接云端（可选）

在 WSL 或 Linux 中运行 `python3 deploy.py harness init --mode cloud`。为 `harness.cloud.toml` 配置另一个空库、云端模型和 [Filesystem](filesystem_service/README.md)。需要执行命令时启用 [Sandbox](sandbox_service/README.md)。运行 `python3 deploy.py harness start --mode cloud`。

本机 `[runtime]` 的 `cloud_url` 填云端 Harness 地址，WSL 联调可填 `"http://127.0.0.1:5100"`。重启本机服务，点左下角头像，选择「登录云端」登录或注册。项目、最近聊天和后台任务可以一起查看。新聊天上传附件前即可选位置，已有聊天和项目固定归属。退出云端账号后本机仍可用。

- [部署、双库配置与验证](docs/operations/deployment.md) · [系统架构](docs/architecture.md) · [API 文档](http://127.0.0.1:5000/docs)
- [新建聊天与设置默认位置](docs/frontend/chat.md#选择执行环境) · [项目和文件面板](docs/frontend/projects.md) · [跨会话任务](docs/frontend/tasks.md)
- [按实例接入 MCP](docs/backend/agent/mcp.md) · [对话轨迹](docs/frontend/trajectory.md)

旧的 `harness.toml` 和业务库可继续单独使用。独立实例不会导入旧数据，旧库不能直接当作新库启动。

## 项目文档


- [项目 Wiki](docs/README.md) 。
- 在原聊天里告诉鸽酱「停止旧预览的渲染，保留新预览」，也可以在[任务面板](docs/frontend/tasks.md)手动结束单个后台任务。
- 登录后点左下角头像，选择「设置」。在[个人资料](docs/frontend/chat.md#个人资料)里查看用户名或[更换头像](docs/frontend/chat.md#更换头像)，在[模型](docs/frontend/chat.md#设置模型显示)里勾选聊天时要显示的模型。新账号和新增模型默认全选。
- 点输入栏的模型名，在同一菜单里[切换模型](docs/frontend/chat.md#发送与切换模型)或调整[推理等级](docs/frontend/chat.md#选择思考强度)。按钮只显示模型名，点开菜单可查看当前推理等级。账号分别记住每个模型的档位。
