# Moegal Factory Agent

鸽酱是制作游戏资产时使用的中文 Agent。基于 Pydantic AI 的 Harness 可同时接入 OpenAI Responses、DeepSeek 和其他 Chat Completions 兼容服务，提供多轮对话、项目文件、工具执行和上下文管理。

配置 DeepSeek 官方地址和密钥后，所有聊天模型都能按需[搜索和阅读公开网页](docs/frontend/chat.md#联网搜索与来源)，无需开启沙箱。搜索和读页复用同一把密钥，按 DeepSeek 独立工具接口计费。[启用条件与验证](docs/backend/agent/web.md)

## 启动本地 Harness

1. 准备 Git、Python 3.11+、uv、Node.js 22.12+ 和 npm。在仓库根目录运行 `python deploy.py harness init`。
2. 编辑生成的 `harness.toml`，填写已创建的 UTF-8 PostgreSQL 15+ 数据库连接串、Filesystem 服务地址与令牌，以及[上游模型的 API 地址、Key 和默认模型](docs/operations/deployment.md#上游模型配置)。数据库账号需要建表权限。执行命令还需启用 Sandbox。让 Agent 用 curl 访问网页或 API，见[沙箱联网配置](sandbox_service/README.md#让沙箱命令联网)。首次部署和远程连接见[部署与开发验证](docs/operations/deployment.md)。
3. 运行 `python deploy.py harness start`。首次启动会安装依赖并构建前端。打开[聊天网页](http://127.0.0.1:5000/)创建账号，或查看[运行时 API 文档](http://127.0.0.1:5000/docs)。
4. 在另一个终端运行 `python deploy.py harness status` 检查连接。

## 项目文档


- [项目 Wiki](docs/README.md) 。
- 登录后点左下角头像，选择「设置」。在[个人资料](docs/frontend/chat.md#个人资料)里查看用户名或[更换头像](docs/frontend/chat.md#更换头像)，在[模型](docs/frontend/chat.md#设置模型显示)里勾选聊天时要显示的模型。新账号和新增模型默认全选。
- 点输入栏的模型名，在同一菜单里[切换模型](docs/frontend/chat.md#发送与切换模型)或调整[推理等级](docs/frontend/chat.md#选择思考强度)。按钮会显示当前选择，例如「GPT-6 Astra · High」。账号分别记住每个模型的档位。
