# Moegal Factory Agent Wiki

想跟一遍从发送提问、写入项目文件到收到回复的过程，先读[系统架构与请求链路](architecture.md)。定位具体功能时，可从同一行进入网页操作或后端实现。

| 功能 | [前端](frontend/README.md) | [后端](backend/README.md) |
| --- | --- | --- |
| Windows 桌面版 | [启动、托盘与退出](operations/desktop.md) · [右键菜单](operations/desktop.md#工作台右键菜单) · [前端热更新](operations/desktop.md#开发与调试) | [进程管理](operations/desktop.md#实现入口) · [桌面验证](operations/desktop.md#如何验证) |
| Windows 文件交互 | [打开与定位文件](operations/native-files.md#从哪里操作) · [另存为、复制图片和拖入文件](operations/native-files.md#保存与复制) | [权限与异常](operations/native-files.md#权限与异常) · [配对与传输验证](operations/native-files.md#实现和验证) |
| 数据存储 | [本机独立启动](operations/deployment.md#本地启动) · [数据位置](backend/storage.md#数据放在哪里) | [SQLite 与 PostgreSQL](backend/storage.md) · [事务与验证](backend/storage.md#如何验证) |
| 本机和云端 | [身份与统一侧栏](frontend/chat.md#登录与打开对话) · [任务总览](frontend/tasks.md) | [双端架构](architecture.md#本机与云端怎样协作) · [双库与云端启动](operations/deployment.md#双库与云端启动) |
| 登录与聊天 | [个人资料](frontend/chat.md#个人资料) · [更换头像](frontend/chat.md#更换头像) · [发送、排队、中止与恢复](frontend/chat.md) | [认证、会话 API 与事件流](backend/sessions.md) · [账号头像](backend/sessions.md#账号头像) |
| 模型与上下文 | [设置模型显示](frontend/chat.md#设置模型显示) · [切换模型](frontend/chat.md#发送与切换模型) · [选择思考强度](frontend/chat.md#选择思考强度) · [查看用量与手动压缩](frontend/chat.md#上下文用量与手动压缩) | [模型显示偏好](backend/sessions.md#模型显示偏好) · [思考强度接口](backend/sessions.md#模型思考强度) · [上游模型配置](operations/deployment.md#上游模型配置) · [Agent 运行与工具](backend/agent/README.md) · [压缩与上游请求示例](backend/agent/context.md) |
| 联网搜索 | [展开搜索、读页卡片和查看来源](frontend/chat.md#联网搜索与来源) | [DeepSeek 搜索与网页阅读](backend/agent/web.md) |
| 普通聊天与项目工作区 | [创建与筛选本机和云端项目](frontend/projects.md#创建与筛选项目) · [文件面板](frontend/projects.md#在文件面板整理素材) | [工作区位置与验证](backend/filesystem/README.md#本机与云端工作区) · [大文件读取与下载](backend/filesystem/README.md#文件信息与大文件下载) · [文件和目录操作](backend/filesystem/README.md#文件和目录操作) |
| 项目记忆 | [查看与维护记忆](frontend/projects.md#项目记忆) | [Agent 自主维护与按需读取](backend/agent/memory.md) |
| 上传素材 | [发送附件](frontend/uploads.md) · [预览与下载](frontend/uploads.md#在聊天里预览文件) · [多图参考](frontend/uploads.md#多图参考) | [上传接口、归属与恢复](backend/filesystem/uploads.md) · [图片输入与历史管理](backend/agent/context.md#图片输入与历史图片) |
| 执行环境 | [选择本地或云端沙箱](frontend/chat.md#选择执行环境) | [固定位置与接口](backend/sessions.md#执行环境偏好) · [命令路由](architecture.md#命令在哪里执行) |
| 命令与后台任务 | [查看日志与结束任务](frontend/tasks.md) | [沙箱执行与项目卷](backend/sandbox/README.md) · [Agent 取消任务与运行时限](backend/agent/tasks.md#取消单个后台任务) · [任务通知与历史回查](backend/agent/tasks.md) |
| MCP 工具与文件任务 | [查看进度、预览和下载结果](frontend/tasks.md#查看进度和输出文件) | [MCP 服务配置与验证](backend/agent/mcp.md) · [任务间复用工作区文件](backend/agent/tasks.md#统一任务结果与项目产物) |
| 排查一次回复 | [阅读对话轨迹](frontend/trajectory.md) | [轨迹采集与订阅接口](backend/agent/trajectory.md) |

本地启动、SSH 转发、常驻部署和测试命令见[部署与开发验证](operations/deployment.md)。子服务的安装和运维分别见 [Filesystem README](../filesystem_service/README.md) 和 [Sandbox README](../sandbox_service/README.md)。

## 随代码更新

修改功能时，在同一次变更里更新受影响的专题。例如，改了任务检索的日期语义，就更新[历史任务案例](backend/agent/tasks.md#找回上周导出的警告)和对应的验证用例。改了压缩后保留的消息，就核对[上游请求示例](backend/agent/context.md#上游模型收到的消息)。跨模块调用有变化时，同步更新[系统架构](architecture.md)和调用双方的专题。

新增功能时，把入口放在上表，并在专题里写明使用场景、实现入口和如何验证。首页导航或首次启动步骤有变时，同步更新[项目 README](../README.md)。仓库维护约定见 [AGENTS.md](../AGENTS.md)。
