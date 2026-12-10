# Moegal Factory Agent

鸽酱是制作游戏资产时使用的中文 Agent。

## 启动本地 Harness

1. 准备 Git、Python 3.11+、uv、Node.js 22.12+ 和 npm。在仓库根目录运行 `python deploy.py harness init`。
2. 编辑生成的 `harness.toml`，填写已创建的 UTF-8 PostgreSQL 15+ 数据库连接串、Filesystem 服务地址与令牌，以及 DeepSeek 密钥。数据库账号需要建表权限。执行命令还需启用 Sandbox。让 Agent 用 curl 访问网页或 API，见[沙箱联网配置](sandbox_service/README.md#让沙箱命令联网)。首次部署和远程连接见[部署与开发验证](docs/operations/deployment.md)。
3. 运行 `python deploy.py harness start`。首次启动会安装依赖并构建前端。打开[聊天网页](http://127.0.0.1:5000/)创建账号，或查看[运行时 API 文档](http://127.0.0.1:5000/docs)。
4. 在另一个终端运行 `python deploy.py harness status` 检查连接。

## 项目文档


- [项目 Wiki](docs/README.md) 可以按功能查找[前端操作](docs/frontend/README.md)和[后端实现](docs/backend/README.md)。[系统架构](docs/architecture.md) 从一次提问追到文件写入、命令执行和结果回传。
- [多图参考](docs/frontend/uploads.md#多图参考)：在视觉模型中上传、粘贴图片并按图号比较，也可让 Agent 查看工作区生成的图片。
- [聊天附件预览](docs/frontend/uploads.md#在聊天里预览文件)支持在消息里查看文档、表格、图片及其他常见文件。点卡片可预览，点下载图标可保存原件。
