# Moegal Factory Agent

鸽酱是制作游戏资产时使用的中文 Agent。基于 Pydantic AI 的 Harness 可同时接入 OpenAI Responses、DeepSeek 和其他 Chat Completions 兼容服务，提供多轮对话、项目文件、工具执行和上下文管理。

配置 DeepSeek 官方地址和密钥后，所有聊天模型都能按需[搜索和阅读公开网页](docs/frontend/chat.md#联网搜索与来源)，无需开启沙箱。搜索和读页复用同一把密钥，按 DeepSeek 独立工具接口计费。[启用条件与验证](docs/backend/agent/web.md)

## 启动本地 Harness

1. 准备 Git、Python 3.11+、uv、Node.js 22.12+ 和 npm。在仓库根目录运行 `python deploy.py harness init`。
2. 编辑生成的 `harness.toml`，填写已创建的 UTF-8 PostgreSQL 15+ 数据库连接串和[上游模型的 API 地址、Key 和默认模型](docs/operations/deployment.md#上游模型配置)。数据库账号需要建表权限。仅使用本机工作区时，Filesystem 令牌可以留空。云端工作区和云端上传需要配置 Filesystem，云端命令还需启用 Sandbox。让 Agent 用 curl 访问网页或 API，见[沙箱联网配置](sandbox_service/README.md#让沙箱命令联网)。首次部署和远程连接见[部署与开发验证](docs/operations/deployment.md)。
3. 运行 `python deploy.py harness start`。首次启动会安装依赖并构建前端。打开[聊天网页](http://127.0.0.1:5000/)创建账号，或查看[运行时 API 文档](http://127.0.0.1:5000/docs)。
4. 在另一个终端运行 `python deploy.py harness status` 检查连接。

登录后在[设置 → 执行环境](docs/frontend/chat.md#选择执行环境)选择普通聊天和新项目的默认位置。创建项目时也能直接指定「本机 Windows」或「云端沙箱」。位置一经创建就固定。左侧栏的[筛选项目](docs/frontend/projects.md#创建与筛选项目)可按位置切换项目列表。

普通聊天和项目都有[文件面板](docs/frontend/projects.md#在文件面板整理素材)。Agent 文件工具、前台命令和后台命令共用工作目录，在上传区保留的原件可从 `user_upload/模型.glb` 读取，也可直接向普通目录添加文件。面板支持[预览图片和文档、分段下载高模](docs/backend/filesystem/README.md#文件信息与大文件下载)，以及[新建目录、改名、移动、复制和删除](docs/backend/filesystem/README.md#文件和目录操作)。普通聊天在本机和云端各自保存文件，切换环境不会复制文件。云端沙箱回收后，`/workspace` 中的文件仍然保留。同一项目的聊天共享文件。[工作区位置与验证](docs/backend/filesystem/README.md#本机与云端工作区)

**所有登录用户都能选择本机 Windows。** 在装有 PowerShell 的 Windows 上运行 Harness 时，[PowerShell](moegal_factory/runtime/powershell.py) 直接以 Harness 的系统账号运行命令，没有沙箱隔离。这里的本机指运行 Harness 的电脑。

可在 `harness.toml` 中按执行环境[接入 MCP 工具](docs/backend/agent/mcp.md)，默认不连接任何服务。普通工具直接返回结果，耗时工具可交给后台队列。本机文件任务在普通聊天或项目目录中直接处理大文件。通过聊天中的任务行或[任务详情](docs/frontend/tasks.md#查看进度和输出文件)查看进度、预览图片和文档、下载模型或定位文件。

## 项目文档


- [项目 Wiki](docs/README.md) 。
- 在原聊天里告诉鸽酱「停止旧预览的渲染，保留新预览」，也可以在[任务面板](docs/frontend/tasks.md)手动结束单个后台任务。
- 登录后点左下角头像，选择「设置」。在[个人资料](docs/frontend/chat.md#个人资料)里查看用户名或[更换头像](docs/frontend/chat.md#更换头像)，在[模型](docs/frontend/chat.md#设置模型显示)里勾选聊天时要显示的模型。新账号和新增模型默认全选。
- 点输入栏的模型名，在同一菜单里[切换模型](docs/frontend/chat.md#发送与切换模型)或调整[推理等级](docs/frontend/chat.md#选择思考强度)。按钮只显示模型名，点开菜单可查看当前推理等级。账号分别记住每个模型的档位。
