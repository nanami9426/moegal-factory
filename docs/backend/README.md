# 后端模块

[Wiki 首页](../README.md) · [系统架构](../architecture.md) · [前端专题](../frontend/README.md)

浏览器和 API 客户端都访问 Harness。会话服务和 Agent 在同一个 Harness 进程内运行，文件网关和沙箱节点通过内部 HTTP 接口提供服务。[FastAPI 应用装配](../../moegal_factory/app.py)

| 模块 | 职责 | 调用关系 |
| --- | --- | --- |
| [账号与会话](sessions.md) | 校验登录和会话归属，保存提问、排队、推送快照和增量 | 从 PostgreSQL 恢复会话，校验项目绑定后启动本轮 Agent。 |
| [Agent](agent/README.md) | 选择模型、装配工具，准备上游请求并处理工具结果 | 调用可配置的上游模型服务，按需使用文件网关与沙箱。会话服务将后台任务结果送回 Agent。[上下文](agent/context.md) · [任务回查](agent/tasks.md) · [轨迹](agent/trajectory.md) |
| [文件系统](filesystem/README.md) | 管理项目目录、文本版本和[上传原件](filesystem/uploads.md) | 网页面板与 Agent 文件工具共用 Harness 的文件客户端。启用项目配额时，网关调用沙箱协调器设置配额。 |
| [后台任务](agent/tasks.md) | 登记、分发、跟踪任务并通知原会话 | [调度器](../../moegal_factory/jobs/queue.py) 按已保存的任务类型和执行器同步状态、取消和日志。 |
| [沙箱](sandbox/README.md) | 执行前台和后台命令、保存近期日志、回收容器 | 挂载文件系统的项目卷和只读原件目录，向 Harness 提供状态、日志和结果。 |

PostgreSQL 保存账号、[自定义头像](sessions.md#账号头像)、项目归属、会话历史、压缩检查点、轨迹和任务结果快照。聊天附件与项目文件由网关落盘，节点队列和近期任务日志保存在沙箱的 SQLite 中。[数据库初始化](../../moegal_factory/database.py) · [文件网关](../../filesystem_service/app.py) · [节点任务队列](../../sandbox_service/jobs.py)

各模块的测试入口列在专题里，测试库配置和命令见[开发验证](../operations/deployment.md#开发验证)。
