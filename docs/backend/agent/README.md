# Agent 运行与工具

[后端](../README.md) · [系统架构](../../architecture.md)

会话服务在处理一轮提问时创建 `ChatRun`，把选定模型、会话历史、项目文件客户端和工具一起交给 Pydantic AI。同步请求走 `ChatRun.reply`，网页流式回复走 `ChatRun.stream`，两条路径共用 `prepare_tools`。[会话服务](../../../moegal_factory/chat/service.py) · [每轮运行入口](../../../moegal_factory/harness/run.py)

## 模型如何看到当前提问

固定系统指令标明模型显示名，缺省时用模型 ID。本轮的当地日期及时区作为历史尾部的独立标记传递，不改写过去的系统指令。排队消息保留提交时选的模型，开始执行时才和上次成功回复的模型比较。有切换时，Harness 在用户提问之后放入一条独立的切换记录。随消息发送的附件也以 ID、逻辑路径、大小和删除标记进入请求。[模型身份与指令](../../../moegal_factory/models/context.py) · [模型目录与默认选择](../../../moegal_factory/models/catalog.py)

回复 Agent 与生成会话标题的 Agent 由同一工厂模块创建。每次请求前，Harness 可以把后台任务通知送进历史，或压缩过长的历史。查看一次实际请求时，可以从轨迹里对照用户原话和工具结果。[Agent 工厂](../../../moegal_factory/harness/agent.py) · [上下文与上游请求示例](context.md) · [对话轨迹采集](trajectory.md)

## 本轮有哪些工具

| 启用条件 | 工具 | 调用去向 |
| --- | --- | --- |
| 会话已绑定项目并通过归属检查 | `list_directory`、`read_file`、`write_file` | 项目文件客户端向 Filesystem 读写。修改时传入上次读取的版本。[文件写入示例](../filesystem/README.md#两个聊天同时修改怎么办) |
| Harness 已连接上传服务（包括暂时没有原件） | `list_uploads`、`read_upload` | 按当前归属列出原件，无原件时返回空列表；按 ID 和字节位置分段读取时仍核对归属。[附件读取示例](../filesystem/uploads.md#按-id-读取原件) |
| Harness 已启用 Sandbox | `run_command` | 交给本轮前台沙箱，命令输出直接返回模型。[工作目录与租约](../sandbox/README.md#工作目录与租约) |
| 已启用 Sandbox 且本轮有任务协调器 | `submit_command`、`list_tasks`、`search_tasks`、`get_task_result` | 交给 Harness 的任务协调器，分别用于提交、跟踪和回查本会话任务。[历史回查示例](tasks.md#找回上周导出的警告) |

工具定义和启用条件都在[工具装配](../../../moegal_factory/harness/tools.py)。[工作区测试](../../../tests/test_workspaces.py)检查同步、流式入口实际向模型声明的工具，[模型测试](../../../tests/test_models.py)检查切换提示和模型身份。

## 长任务和中断恢复

一轮可以发出任意多次有效模型请求。窗口压力交给[上下文压缩](context.md)，没有累计 token 或请求次数额度。沙箱自身的配额和超时仍然有效。

- 上游临时连接错误、超时、429 和 5xx 最多重试两次；重试失败的模型步骤，不重放已执行的工具。其他异常需要用户主动继续。
- 相同工具和参数三次返回相同结果时，向模型追加调整方法的提醒；同一循环再次出现时停止本轮。不同文件、不同参数或实际变化的结果不以次数判定为循环。
- 网页轮次通过 SDK 的 `StepPersistence` 保存最新完整边界、未完成前沿及工具回执。点「继续回答」从已保存的消息恢复，原命令卡片不重新执行。未确认的操作会得到不确定的回执，需要先核查实际状态。前台临时容器已回收时，不能假设里面的文件和已安装依赖还存在。

[执行策略](../../../moegal_factory/harness/policy.py) · [执行检查点](../../../moegal_factory/chat/recovery.py) · [长任务测试](../../../tests/test_execution_policy.py) · [命令恢复测试](../../../tests/test_sandbox.py)
