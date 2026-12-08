# Moegal Factory Agent

鸽酱是制作游戏资产时使用的中文 Agent。你可以在网页里让它把角色设定写进项目文件、提交耗时的导出任务，或找回上周某次导出的警告。Harness 用 Pydantic AI 调用 DeepSeek，通过 PostgreSQL 保存会话、任务与压缩检查点。

## 启动本地 Harness

1. 准备 Git、Python 3.11+、uv、Node.js 22.12+ 和 npm。在仓库根目录运行 `python deploy.py harness init`。
2. 编辑生成的 `harness.toml`，填写已创建的 UTF-8 PostgreSQL 15+ 数据库连接串、Filesystem 服务地址与令牌，以及 DeepSeek 密钥。数据库账号需要建表权限。执行命令还需启用 Sandbox。首次部署和远程连接见[部署与开发验证](docs/operations/deployment.md)。
3. 运行 `python deploy.py harness start`。首次启动会安装依赖并构建前端。打开[聊天网页](http://127.0.0.1:5000/)创建账号，或查看[运行时 API 文档](http://127.0.0.1:5000/docs)。
4. 在另一个终端运行 `python deploy.py harness status` 检查连接。前台启动的服务可用 Ctrl+C 关闭。

## 项目文档

- 桌面左侧图标栏顶部可展开历史并开始新对话，底部的紫色头像可打开退出菜单。手机先从顶部打开历史抽屉，再点底部头像。新老账号共用随前端发布的一份默认头像。[网页聊天](docs/frontend/chat.md#登录与打开对话)
- [项目 Wiki](docs/README.md) 可以按功能查找[前端操作](docs/frontend/README.md)和[后端实现](docs/backend/README.md)。[系统架构](docs/architecture.md) 从一次提问追到文件写入、命令执行和结果回传。
- [上传与附件](docs/frontend/uploads.md) 说明怎样提供角色设定、在项目里共享素材，以及下载或删除原件。
- [历史任务回查](docs/backend/agent/tasks.md#找回上周导出的警告) 说明怎样在原会话按描述找到以前的导出任务，再核对输出。
- [上下文管理](docs/backend/agent/context.md#上游模型收到的消息) 用请求 JSON 展示压缩后模型能看到哪些消息。
