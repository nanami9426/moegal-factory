# Moegal Factory Agent

鸽酱是制作游戏资产时使用的中文 Agent。基于 Pydantic AI 的 Harness 可同时接入 OpenAI Responses、DeepSeek 和其他 Chat Completions 兼容服务，提供多轮对话、项目文件、工具执行和上下文管理。

配置 DeepSeek 官方地址和密钥后，所有聊天模型都能按需[搜索和阅读公开网页](docs/frontend/chat.md#联网搜索与来源)，无需开启沙箱。搜索和读页复用同一把密钥，按 DeepSeek 独立工具接口计费。[启用条件与验证](docs/backend/agent/web.md)

## 启动本机工作台

1. 在 Windows 准备 Git、Python 3.11+、uv、Node.js 22.12+ 和 npm。仅使用本机工作台时无需 WSL、Docker 或 PostgreSQL 服务。
2. 在仓库根目录运行 `python deploy.py harness init --mode local`，编辑生成的 `harness.local.toml`，填写[上游模型地址、密钥和默认模型](docs/operations/deployment.md#上游模型配置)。只用本机时将 `runtime.cloud_url` 留空。
3. 选择下表中的一个入口。首次启动会准备项目依赖并创建 SQLite 文件。工作台自动进入本机身份。另开终端运行 `python deploy.py harness status --mode local` 查看数据库路径和服务状态。

| 入口 | 在仓库根目录运行 |
| --- | --- |
| [Windows 桌面开发版](docs/operations/desktop.md) | `python deploy.py desktop start`。需 Rust MSVC、Visual C++、Windows SDK 和 WebView2，可先运行 `python deploy.py desktop doctor`。 |
| 桌面前端热更新 | `python deploy.py desktop dev`。已有调试后端时追加 `--external-backend`。 |
| [浏览器工作台](http://127.0.0.1:5000/) | `python deploy.py harness start --mode local`。只用浏览器无需安装 Rust。 |

桌面版第一次构建后可双击 `frontend\src-tauri\target\release\moegal-desktop.exe`，请保留源码目录和项目虚拟环境。**关窗会隐藏到托盘，彻底退出请选择托盘里的「退出鸽酱」。** 选择「连接现有服务」时，退出桌面会保留原有后端。

在 Windows 桌面版里，右键项目可以打开目录，右键素材可以定位、另存为或复制图片。更新后请同时重启本机服务和桌面程序，在托盘「本机服务状态」中确认配对成功。[原生文件操作与验证](docs/operations/native-files.md)

本机数据库默认为 `%LOCALAPPDATA%\MoegalFactory\database\moegal.db`。聊天、偏好、项目索引和任务保存在 SQLite 中。项目文件和[上传原件](docs/frontend/uploads.md)由 `native.workspace_root` 管理。已有本机 PostgreSQL 配置的用户请将 `[database]` 下的 `dsn`、`test_dsn` 替换为 `path = ""`。本机从新库开始，旧数据不导入。[存储位置与验证](docs/backend/storage.md)

**PowerShell 使用运行 Harness 的 Windows 账号权限，没有沙箱隔离。** 本机入口只允许回环访问。模型请求仍会发送给所配置的上游，使用远程模型时需要网络连接。

## 连接云端（可选）

在 WSL 或 Linux 中运行 `python3 deploy.py harness init --mode cloud`。为 `harness.cloud.toml` 配置独立的 PostgreSQL 15+ 数据库、云端模型和 [Filesystem](filesystem_service/README.md)。需要执行命令时启用 [Sandbox](sandbox_service/README.md)。运行 `python3 deploy.py harness start --mode cloud`。

本机 `[runtime]` 的 `cloud_url` 填云端 Harness 地址，WSL 联调可填 `"http://127.0.0.1:5100"`。重启本机服务，在新建普通聊天时点右上角的位置选择器，选择「云端沙箱」后按提示登录或注册。项目、最近聊天和后台任务可以一起查看。首页 `/` 的选择与「设置 → 执行环境」同步。已有聊天和项目固定归属。退出云端账号后本机仍可用。

- [部署、双库配置与验证](docs/operations/deployment.md) · [系统架构](docs/architecture.md) · [API 文档](http://127.0.0.1:5000/docs)
- [新建聊天与设置默认位置](docs/frontend/chat.md#选择执行环境) · [项目和文件面板](docs/frontend/projects.md) · [跨会话任务](docs/frontend/tasks.md)
- [按实例接入 MCP](docs/backend/agent/mcp.md) · [对话轨迹](docs/frontend/trajectory.md)

旧的 `harness.toml` 和业务库可继续单独使用。独立实例不会导入旧数据，旧库不能直接当作新库启动。

## 项目文档


- [项目 Wiki](docs/README.md) 。
- 在原聊天里告诉鸽酱「停止旧预览的渲染，保留新预览」，也可以在[任务面板](docs/frontend/tasks.md)手动结束单个后台任务。
- 登录后点左下角头像，选择「设置」。在[个人资料](docs/frontend/chat.md#个人资料)里查看用户名或[更换头像](docs/frontend/chat.md#更换头像)，在[模型](docs/frontend/chat.md#设置模型显示)里勾选聊天时要显示的模型。新账号和新增模型默认全选。
- 点输入栏的模型名，在同一菜单里[切换模型](docs/frontend/chat.md#发送与切换模型)或调整[推理等级](docs/frontend/chat.md#选择思考强度)。按钮只显示模型名，点开菜单可查看当前推理等级。账号分别记住每个模型的档位。
