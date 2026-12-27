# 后端模块

[Wiki 首页](../README.md) · [系统架构](../architecture.md) · [前端专题](../frontend/README.md)

本机和云端分别运行 [Harness](../../moegal_factory/app.py)，每个实例管理自己的账号、会话、模型、数据库和后台任务。云端实例通过内部 HTTP 接口使用文件网关和沙箱。本机通过进程内文件服务、PowerShell 和本机 MCP 工作。[双端架构](../architecture.md#本机与云端怎样协作) · [执行环境](sessions.md#执行环境偏好)

| 模块 | 职责 | 调用关系 |
| --- | --- | --- |
| [账号与会话](sessions.md) | 校验登录和会话归属，保存提问、排队、推送快照和增量 | 从[所属业务库](storage.md)恢复会话，校验项目绑定后启动本轮 Agent。 |
| [Agent](agent/README.md) | 选择模型、装配工具，准备上游请求并处理工具结果 | 调用可配置的上游模型服务，按需使用文件网关与沙箱。会话服务将后台任务结果送回 Agent。[上下文](agent/context.md) · [任务回查](agent/tasks.md) · [轨迹](agent/trajectory.md) |
| [文件系统](filesystem/README.md) | 管理普通聊天和项目目录、[分段下载](filesystem/README.md#文件信息与大文件下载)、文本版本和[上传原件](filesystem/uploads.md) | 网页面板与 Agent 文件工具由[工作区管理器](../../moegal_factory/workspaces/store.py)统一分发到 Windows 目录或云端网关。启用共享卷配额时，网关调用沙箱协调器设置配额。 |
| [后台任务](agent/tasks.md) | 登记、分发、跟踪任务并通知原会话 | [调度器](../../moegal_factory/jobs/queue.py) 按已保存的任务类型和执行器同步状态、取消和日志。 |
| [MCP 工具](agent/mcp.md) | 按环境发现工具，分开处理直接调用和后台任务 | [MCP 执行器](../../moegal_factory/jobs/mcp.py)按服务管理并发、进度、取消和超时。[任务文件接口](../../moegal_factory/workspaces/tasks.py)解析原件和工作文件，调度器核对输出版本。 |
| [沙箱](sandbox/README.md) | 执行前台和后台命令、保存近期日志、回收容器 | 挂载会话或项目目录及只读原件目录，向 Harness 提供状态、日志和结果。 |

本机 SQLite 和云端 PostgreSQL 分别保存账号、[自定义头像](sessions.md#账号头像)、项目归属、会话历史、压缩检查点、轨迹和任务结果快照。上传原件与工作区文件按位置保存在本机或云端，节点队列和近期任务日志保存在沙箱的 SQLite 中。[数据库初始化](../../moegal_factory/database.py) · [文件网关](../../filesystem_service/app.py) · [节点任务队列](../../sandbox_service/jobs.py)

各模块的测试入口列在专题里，测试库配置和命令见[开发验证](../operations/deployment.md#开发验证)。
