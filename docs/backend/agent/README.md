# Agent 运行与工具

[后端](../README.md) · [系统架构](../../architecture.md)

会话服务在处理一轮提问时创建 `ChatRun`，把选定模型、会话历史、当前工作区的文件客户端和工具一起交给 Pydantic AI。同步请求走 `ChatRun.reply`，网页流式回复走 `ChatRun.stream`，两条路径共用 `prepare_tools`。[会话服务](../../../moegal_factory/chat/service.py) · [每轮运行入口](../../../moegal_factory/harness/run.py)

## 上游模型与能力

启动时，[Agent 工厂](../../../moegal_factory/harness/agent.py) 为每个已配置密钥的供应商创建独立 HTTP 客户端。[模型目录](../../../moegal_factory/models/catalog.py) 为 OpenAI 创建 `OpenAIResponsesModel`，为 DeepSeek 和其他兼容服务创建 `OpenAIChatModel`。两类模型共用工具、轨迹钩子与重试策略。选择接口只看[供应商名称](../../operations/deployment.md#上游模型配置)，即使模型同名也能分别路由。

`GET /models` 并行刷新各上游目录，未能取得的部分供应商会单独提示。普通聊天短时间内复用所选供应商的目录缓存，模型名称、窗口和视觉能力直接读取上游；视觉能力缺失时使用 SDK 的明确信息，仍未知时默认支持图片输入。[视觉能力判断](../../../moegal_factory/models/capabilities.py) · [模型目录测试](../../../tests/test_models.py)。所有模型使用 `供应商ID::模型ID` 区分同名模型，路由时将原始模型 ID 交给相应上游。未指定模型的 API 请求直接使用配置的默认模型，标题生成也使用该模型。排队、恢复及后台任务续答沿用各自保存的模型，压缩使用该次操作选定的模型。

[模型目录](../../../moegal_factory/models/catalog.py) · [模型选择](../../../moegal_factory/models/selection.py) · [通用上游离线测试](../../../tests/test_models.py)

## 模型如何看到当前提问

固定系统指令只用上游模型名称标明模型身份，缺省时用不带供应商前缀的模型 ID。例如网页显示 `DeepSeek · DeepSeek-V4.1-Flash`，发给模型的身份指令是「你是DeepSeek-V4.1-Flash。」。本轮的当地日期及时区作为历史尾部的独立标记传递，不改写过去的系统指令。排队消息保留提交时选的模型，开始执行时才和上次成功回复的模型比较。有切换时，Harness 在用户提问之后放入一条独立的切换记录。随消息发送的附件也以 ID、逻辑路径、大小和删除标记进入请求。支持视觉的模型还会收到带图号的实际像素。[模型身份与指令](../../../moegal_factory/models/context.py) · [模型目录与默认选择](../../../moegal_factory/models/catalog.py) · [图片输入](context.md#图片输入与历史图片)

回复 Agent 与生成会话标题的 Agent 由同一工厂模块创建。每次请求前，Harness 可以把后台任务通知送进历史，或压缩过长的历史。查看一次实际请求时，可以从轨迹里对照用户原话和工具结果。[Agent 工厂](../../../moegal_factory/harness/agent.py) · [上下文与上游请求示例](context.md) · [对话轨迹采集](trajectory.md)

## 本轮有哪些工具

| 启用条件 | 工具 | 调用去向 |
| --- | --- | --- |
| 当前环境已接入文件服务 | `list_directory`、`read_file`、`write_file` | 普通聊天和项目都能读写工作区文本，新增文件自动创建父目录，修改时传入上次读取的版本。云端命令执行后[自动复用当前沙箱](../sandbox/README.md#命令之后继续用文件工具)。上传原件只读。[文件写入示例](../filesystem/README.md#两个聊天同时修改怎么办) |
| 当前环境已接入文件服务 | `file_info`、`read_binary` | 查询大小、类型和管理版本，按偏移读取最多 4096 字节，返回十六进制。[读取模型文件头](../filesystem/README.md#文件信息与大文件下载) |
| 当前环境已接入文件服务 | `manage_file` | 组织普通文件和目录，支持从上传区复制原件。改名、移动或删除要传 `file_info` 的版本。操作回执进入[中断恢复](../../../moegal_factory/chat/recovery.py)。[参数示例](../filesystem/README.md#文件和目录操作) |
| 会话已绑定项目并通过归属检查 | `delete_memory_file` | 仅删除 `memory/` 内的单个文本文件，删除前要核对版本。[项目记忆](memory.md) |
| Harness 已连接上传服务（包括暂时没有原件） | `list_uploads`、`read_upload` | 按当前归属列出原件，无原件时返回空列表；按 ID 和字节位置分段读取时仍核对归属。[附件读取示例](../filesystem/uploads.md#按-id-读取原件) |
| 所有聊天模型 | `list_images` | 按页列出本会话的图号、轮次、附件 ID、快照及删除标记。 |
| 已配置 DeepSeek 官方地址和密钥 | `web_search`、`web_fetch` | 各聊天模型都可[搜索公开资料、阅读原文并引用来源](web.md)，无需绑定项目或启用沙箱。 |
| 支持视觉输入的模型 | `read_image` | 按 ID 观察原件或图片快照；按工作区路径观察渲染结果。云端启动前台沙箱后走同一容器的只读接口。Windows 从项目或普通聊天的本机工作目录读取。 |
| 所选环境支持命令 | `run_command` | 在[云端沙箱](../sandbox/README.md#工作目录与租约)使用 Bash，或在[本机 Windows](../../../moegal_factory/jobs/windows.py) 使用 PowerShell，直接返回命令输出。 |
| 所选环境支持后台命令 | `submit_command` | 提交到本轮对应的后台执行器，返回任务编号和状态。 |
| 本轮环境已发现可用的 MCP 服务 | `mcp_<服务名>__<工具名>` | 默认直接返回工具结果。列入 `background_tools` 的工具提交到[后台任务队列](tasks.md#执行器与历史记录)，返回任务编号。[接入 MCP 服务](mcp.md) |
| 有可用执行器，或当前会话已有任务记录 | `cancel_task` | 按编号[取消本会话的单个后台任务](tasks.md#取消单个后台任务)，由原执行器确认最终状态。 |
| 有可用执行器，或当前会话已有任务记录 | `list_tasks`、`search_tasks`、`get_task_result` | 跟踪和回查本会话任务。未连接执行器时仍能读取已保存的结果。[历史回查示例](tasks.md#找回上周导出的警告) |

[工具装配](../../../moegal_factory/harness/tools.py)按可用能力加入各组工具。[工作区测试](../../../tests/test_workspaces.py)和[联网测试](../../../tests/test_web_tools.py)检查同步、流式入口实际向模型声明的工具，[模型测试](../../../tests/test_models.py)检查切换提示和模型身份。

[ChatRun](../../../moegal_factory/harness/run.py) 在每轮指令中写明用户选定的执行环境、可用性和目录规则。[工具装配](../../../moegal_factory/harness/tools.py) 按该位置选择命令工具和 MCP 服务。环境不可用时仍会告知模型用户选择了哪里。在两端分别提问后可检查各自的指令和工具描述，或运行[执行环境测试](../../../tests/test_execution_environment.py)。

例如，把[测试服务](../../../tests/fixtures/mcp_server.py)登记为本机的 `demo`，将 `work` 配置为后台工具。选择本机后，模型可直接调用 `mcp_demo__peek` 获取工作目录名，也可调用 `mcp_demo__work` 提交任务。新建云端普通聊天后，该聊天的工具列表中看不到这两个本机工具。发现服务失败时，其余工具仍可用。[工具发现与分发](../../../moegal_factory/mcp/toolsets.py)

在[对话轨迹](../../frontend/trajectory.md)里展开一次上游请求，可以对照 `tools` 和模型输入。Responses 的指令可见于 `instructions` 或 `input`，Chat Completions 的指令位于 `messages`。例如启用沙箱后台命令时，指令告诉模型把预计超过 60 秒的命令交给后台，`get_task_result` 的工具描述说明怎样传 `wait=true`。图片指令约定每条用户消息都从图1开始编号，只有占位符时需要取回图片才能判断视觉细节。

例如模型运行命令保存 `render.png` 后，可调用 `read_image(path="render.png")`，Harness 将该版本保存为会话内快照并把像素送入下一次模型请求。后来渲染图被覆盖，旧快照仍可以用返回的 ID 重看。会话级快照按内容去重，上限 64 MiB，删除会话时清理。用户上传图片不需要另存快照。[视觉工具与快照](../../../moegal_factory/harness/images.py) · [离线模型测试](../../../tests/test_images.py)

## 长任务和中断恢复

一轮可以发出任意多次有效模型请求。窗口压力交给[上下文压缩](context.md)，没有累计 token 或请求次数额度。沙箱自身的配额和超时仍然有效。

- 上游临时连接错误、超时、限流（429）和 5xx 最多重试两次；重试失败的模型步骤，不重放已执行的工具。上游明确报告欠费或额度耗尽（例如 HTTP 402 或 `insufficient_quota`）时不自动重试，保存执行进度并由用户处理后继续。其他异常也需要用户主动继续。[失败原因与上游返回](trajectory.md#模型请求失败时记录什么)
- 相同工具和参数三次返回相同结果时，向模型追加调整方法的提醒；同一循环再次出现时停止本轮。不同文件、不同参数或实际变化的结果不以次数判定为循环。
- 网页轮次通过 SDK 的 `StepPersistence` 保存最新完整边界、未完成前沿及工具回执。点「继续回答」从已保存的消息恢复，原命令卡片不重新执行。未确认的操作会得到不确定的回执，需要先核查实际状态。前台容器回收后，`/workspace` 的文件仍可读取，临时安装到容器系统中的依赖需要重新检查。
- 所有 MCP 工具都可能改变外部状态。恢复时，若上次调用没有可靠回执，Harness 会拦住同名同参数的重复调用。后台工具可先用 `list_tasks` 或 `search_tasks` 核实是否已提交，再按编号查询结果。

[执行策略](../../../moegal_factory/harness/policy.py) · [执行检查点](../../../moegal_factory/chat/recovery.py) · [长任务测试](../../../tests/test_execution_policy.py) · [命令恢复测试](../../../tests/test_sandbox.py)
