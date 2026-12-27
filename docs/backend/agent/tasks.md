# 后台任务的取消、通知与历史回查

[Agent](README.md) · [MCP 服务](mcp.md) · [沙箱执行节点](../sandbox/README.md) · [网页任务面板](../../frontend/tasks.md)

Agent 把耗时命令或 MCP 工具调用交给后台后，可以继续处理当前提问。Harness 里的 [RunJobs](../../../moegal_factory/chat/jobs.py) 负责把任务和原会话对应起来，将执行结果送回模型。[任务调度器](../../../moegal_factory/jobs/queue.py) 管理生命周期，[执行器](../../../moegal_factory/jobs/executors.py) 负责提交、查询、取消和读取日志。短命令和前台 MCP 工具直接返回结果。

| Agent 工具 | 适用场景 | 结果从哪里来 |
| --- | --- | --- |
| `submit_command` | 提交一次耗时命令 | Harness 登记后联系对应的执行器，返回任务编号和提交或排队回执。 |
| `mcp_<服务名>__<工具名>` | 调用列入 `background_tools` 的工具 | [工具分发](../../../moegal_factory/mcp/toolsets.py)登记任务并返回编号，实际调用由独立的 [MCP 执行器](../../../moegal_factory/jobs/mcp.py)完成。 |
| `list_tasks` | 用户问「还在跑吗」 | 查询本会话的活动任务，运行中的任务可附最近输出。 |
| `cancel_task` | 停止不再需要的后台任务 | 按任务编号请求原执行器取消，返回当前状态和已有结果。 |
| `search_tasks` | 按描述、状态或日期找历史任务 | Harness 在 PostgreSQL 中按会话筛选候选。 |
| `get_task_result` | 已知编号，核对退出码、警告或输出，也可等待任务结束 | 默认读取已保存的结果快照。传 `wait: true` 可等待任务结束，指定日志游标可取一页日志。 |

## 取消单个后台任务

例如，旧预览还在渲染，新预览已经排队。用户说「停掉旧预览，保留新预览」，Agent 可以用 `list_tasks` 核对编号，再向 `cancel_task` 传入旧预览的 ID。

```json
{"job_id":"00000000-0000-4000-8000-000000000200"}
```

[RunJobs.cancel_task](../../../moegal_factory/chat/jobs.py) 和网页的「结束任务」共用 [JobQueue.cancel](../../../moegal_factory/jobs/queue.py)。只能取消当前账号、当前会话中等待提交确认、排队、启动或运行中的任务。其他任务和待发消息不受影响。重复调用返回最新状态，已写入的项目文件不会回滚。

| 回执 | 怎么判断 |
| --- | --- |
| `cancel_requested: true` | 已登记请求，执行器尚未确认。Harness 会在原执行器可用时重试。可用 `get_task_result` 查看进度。 |
| `state: "cancelled"` | 已确认取消。`ended_by` 为 `agent` 表示由 Agent 结束，`user` 表示用户手动结束。 |
| `completed`、`failed`、`timed_out` 或 `interrupted` | 任务已经结束，保留实际状态和结果。 |

取消请求和发起人一起存入 PostgreSQL。等待确认时，`moegal_jobs.snapshot` 中的 `cancel_requested_by` 在重启后仍有效。确认取消后，快照记录 `ended_by`。模型已从取消回执读到最终结果时，Harness 不再重复通知。可在[对话轨迹](trajectory.md)里从 `cancel_task` 打开对应任务，核对状态和原始输出。

**执行时限从任务获准运行后计算。** [云端沙箱](../../../sandbox_service/README.md)的 `background_seconds` 默认 3600 秒，[本机 PowerShell](../../../moegal_factory/config.py) 的 `native.timeout_seconds` 默认 600 秒。每个 [MCP 服务](../../../moegal_factory/mcp/config.py)独立设置 `timeout_seconds` 和 `max_concurrency`，默认每次调用最多 600 秒，同一服务同时执行一个后台任务。超出执行时限时状态为 `timed_out`。下文的[等待超时](#等待耗时任务)只影响本次查询。

取消 Windows stdio 任务会关闭该任务的 MCP 连接、清理子进程及临时目录。通过 HTTP 调用时，Harness 会尽力取消远端操作。`cancelled` 或 `timed_out` 只能确认本次调用已经结束，远端程序可能仍在运行。重试前应先检查实际结果。[连接管理](../../../moegal_factory/mcp/client.py) · [取消与回收测试](../../../tests/test_mcp_flow.py)

## 执行器与历史记录

普通聊天使用[执行环境设置](../../frontend/chat.md#选择执行环境)，项目聊天使用[项目的固定位置](../filesystem/README.md#本机与云端工作区)。模型使用同一个 `submit_command`，无需传入执行器。`RunJobs` 根据本轮保存的选择提交 Bash 或 PowerShell。环境变更后，已有任务仍通过原执行器查询、取消和读取日志。即使执行器离线，原会话也能读取持久化的结果快照。

后台命令与同一位置的前台命令共用[工作目录](../filesystem/README.md#本机与云端工作区)。在云端普通聊天提交 `printf 'done' > status.txt`，等后台任务完成后，在下一轮用 `read_file` 即可读取 `status.txt`。其他普通聊天看不到这个文件。

例如，在已有后台命令的聊天里问「上次导出报了什么警告？」。即使此时关掉 Sandbox，仍可用 `search_tasks` 找到任务，再调用 `get_task_result(job_id)` 读取快照。此时带 `log_after` 的请求会提示执行器不可用。

[注册表](../../../moegal_factory/jobs/registry.py) 按任务类型和已选环境分发。云端命令在 WSL 和远端服务器上都交给沙箱。下表对照了两种命令和[本机测试服务](../../../tests/fixtures/mcp_server.py)的 MCP 工具。

| Agent 调用 | 任务类型 `kind` | 执行器 `backend` | 执行位置 `execution_environment` |
| --- | --- | --- | --- |
| 云端 `submit_command` | `shell` | `sandbox` | `sandbox` |
| 本机 `submit_command` | `windows.shell` | `native` | `windows` |
| `mcp_demo__work` | `mcp.demo.work` | `mcp.demo` | `windows` |

`moegal_jobs` 分开保存这三项。命令原文保存在 `command`，工具参数和工作区文件引用保存在 `payload`。会话展示的任务快照不返回 `payload`。[数据库初始化](../../../moegal_factory/database.py) 首次补充位置时，把已有 `native` 任务标为本机，其余旧任务标为云端。

重启后，排队中的 MCP 任务只有在服务、后台工具和环境仍匹配时才会继续。已经启动的调用标为 `interrupted`，避免重复写入。移除服务、取消后台工具登记或更改执行位置时，原有未完成任务也会中断。历史结果和已保存的日志仍可查。升级前的本机专用程序不再启动，遗留的未完成任务同样中断，即使有同名 MCP 工具也不会改派。[任务恢复](../../../moegal_factory/jobs/managed.py) · [本机旧任务兼容](../../../moegal_factory/jobs/native.py)

## 统一任务结果与项目产物

[JobQueue](../../../moegal_factory/jobs/queue.py) 负责登记、路由和持久化。MCP 工具提交时，Harness 内部调用 `RunJobs.submit_task`，先核对任务类型、本轮环境、会话和项目归属。模型只看到通过 [MCP 发现](../../../moegal_factory/mcp/toolsets.py)的具体工具。

本机普通聊天和项目共用[文件任务接口](../../../moegal_factory/workspaces/tasks.py)。给本机后台工具配置 `workspace_tools` 后，可以把上一次任务已经核验的文件交给它。以下示例使用[资产测试](../../../tests/test_mcp_assets.py)中的 `demo` 服务及其 `copy` 工具，展示 Harness 内部如何提交下一项任务。

```python
previous = await jobs.get_task_result(job_id)
if previous["state"] == "completed" and previous["result"].get("outputs"):
    model = previous["result"]["outputs"][0]
    await jobs.submit_task(
        "mcp.demo.copy", {"title": "模型处理报告"}, "复制模型",
        inputs=[model], output_directory="角色/导出",
    )
```

输入原件用 `{"upload_id": "附件 ID"}`。普通文件用工作区相对路径，可带文件版本。真正执行前，[MCP 客户端](../../../moegal_factory/mcp/client.py)核对原件归属和输入版本，按需创建输出目录，再把校验过的引用和目录作为工具的命名参数传入。传入上一步的完整引用时，即使文件被同名替换也会拒绝处理。大文件由工具直接在工作区读写。HTTP 服务不支持这套本机文件映射。

运行时，[MCP 执行器](../../../moegal_factory/jobs/mcp.py)把进度通知换算为 `progress` 百分比。有阶段名和整数计数时，[状态快照](../../../moegal_factory/jobs/executors.py)还会附带 `stage`。`list_tasks` 和 `get_task_result` 都能读取进度。缺少总量时，工具提供的进度说明进入日志。快照最多保留最近 16 条日志。

普通 MCP 后台工具可以直接返回文本或结构化结果。启用工作区映射的工具还可以在结构化结果的 `outputs` 中声明相对路径和可选用途。以下节选自 `copy` 的返回值。

```json
{
  "needs_review": true,
  "warnings": ["请检查预览"],
  "outputs": [
    {"path": "角色/导出/out.glb", "role": "model"},
    {"path": "角色/导出/预览.png", "role": "preview"},
    {"path": "角色/导出/报告.md", "role": "report"}
  ]
}
```

[结果转换](../../../moegal_factory/mcp/results.py)把声明交给调度器，在原工作区[核验全部文件](../../../moegal_factory/jobs/results.py)。只有指定目录内的普通文件才能进入快照。最终的 `result.outputs` 保存路径、用途、字节数 `size`、媒体类型 `media_type` 和版本 `version`。缺失、越界或重复的文件会导致 `state=failed`、`result.error_type=delivery` 和 `result.execution_completed=true`，不会把部分结果交给下一项任务。程序写入的文件留在工作区，隐藏任务也不会删除文件。

[任务面板](../../frontend/tasks.md#查看进度和输出文件)、Agent 查询和自动续答使用同一份快照。文件移动或删除后原路径失效，历史记录保留。删除普通聊天会清理该聊天的工作区，删除项目中的一条聊天仍保留共享文件，删除项目才清理整个项目。

### 兼容旧项目文本产物

对仍使用旧文本产物机制的其他执行器，调度器继续处理 `artifacts`。例如下面的执行器回执包含一个待保存的文本文件。

```json
{
  "state": "completed",
  "result": {"count": 1},
  "artifacts": [{"name": "out.txt", "content": "示例"}]
}
```

调度器只在成功完成时处理显式产物。它校验项目归属，经文件服务新建 `artifacts/<任务 ID>/out.txt`。重试遇到相同内容时复用已有版本，不覆盖用户的改动。任务快照中的 `result.artifacts` 只包含已确认的 `path` 和 `version`，写入未确认时另有 `result.artifact_error`。没有声明产物时不会自动创建文件。沙箱命令仍可以直接操作挂载的项目卷。

MCP 文件任务使用 `outputs`，不会创建固定的 `artifacts` 文件夹。[端到端测试](../../../tests/test_mcp_flow.py)同时验证 MCP 文件交付和其他执行器保存旧文本产物。

## 从提交到自动续答

1. Harness 先把提交记录写入 PostgreSQL，再用稳定的任务编号联系执行器。PowerShell 和 MCP 后台调用都在运行状态写入数据库后启动。云端命令由沙箱节点接收，提交回执丢失后，Harness 用同一编号重试，节点可识别重复请求。排队任务拿到名额后，原会话可收到一次「已提交」通知。[提交与状态同步](../../../moegal_factory/jobs/queue.py) · [沙箱命令协议](../../../moegal_factory/jobs/sandbox.py) · [节点队列](../../../sandbox_service/jobs.py)
2. Harness 轮询执行器并保存结果快照。模型正在工作时，`RunJobs.before_model_request` 在下一次请求前注入终态通知，内容包括任务编号、执行环境、状态、结果和原始提问。会话空闲时，Harness 可以唤醒原会话，在原任务的执行环境中处理结果。[通知投递](../../../moegal_factory/chat/jobs.py) · [会话调度](../../../moegal_factory/chat/service.py) · [旧通知如何压缩](context.md#哪些内容会缩短)
3. 网页通过会话快照显示任务。Harness 的 `GET /sessions/{id}/tasks/{job}/logs` 按游标取日志，`DELETE /sessions/{id}/tasks/{job}` 请求取消单个任务。删除已结束任务的 `/list-entry` 只隐藏列表条目，历史结果仍可按 ID 查询。[任务接口](../../../moegal_factory/chat/routes.py)

### 等待耗时任务

当下一步依赖后台结果时，Agent 可在调用 `get_task_result` 时指定等待时长。

```json
{"job_id":"00000000-0000-4000-8000-000000000200","wait":true,"timeout_seconds":30}
```

默认不等待。显式等待最长 60 秒，不消耗模型请求。连续三次查询状态不变的活动任务也会转为等待。超时不会取消任务，若没有其他有效工作，模型结束本轮并等待任务完成后自动唤醒。读取日志分页时不要同时传 `wait: true`。

模型已通过工具读到终态时，本轮不再注入相同通知。会话成功提交时一并确认终态已消费。若回复异常中断，任务仍可运行，但原轮次需要用户点击继续，不能用任务通知绕过中断恢复。

## 找回上周导出的警告

例如，用户在 2026 年 12 月 7 日（周一）问「上周导出女主待机动作时，那个警告是什么？」。这次导出可能已经并入[旧任务概况](context.md#哪些内容会缩短)，上下文里只剩成功或失败的数量。Agent 仍可在**同一个会话**里完成以下查询。

1. 调用 `search_tasks`，参数如下。没有指定 `state`，因为成功退出的任务也可能写出警告。

   ```json
   {"keywords": ["女主", "待机"], "created_from": "2026-11-30", "created_before": "2026-12-07"}
   ```

2. 每个关键词都要出现在任务描述、命令或原始提问中。每页至多五条，返回任务 ID、描述、创建时间和状态，更多候选通过 `next_cursor` 翻页。日期按用户当地零点解释，包含起点、排除终点。网页提交浏览器的 IANA 时区，API 客户端可传 `timezone`（如 `Asia/Shanghai`），默认 UTC。
3. 若有两个同名导出，分别传候选 ID 给 `get_task_result(job_id)`。核对命令的 `stdout`、`stderr`，或 MCP 工具的 `result.warnings`。要读取保留的日志，从 `log_after=0` 开始，用 `next_after` 取下一页。`truncated` 表示较早的日志已过期。查询已保存的结果不会重新执行导出。

[任务检索与分页](../../../moegal_factory/chat/task_search.py) · [作用域、取消与恢复测试](../../../tests/test_background_jobs.py) · [200 个历史任务中重启后找回警告的用例](../../../tests/test_compaction.py)

## 验证分发与恢复

先[配置独立测试库](../../operations/deployment.md#开发验证)。在仓库根目录执行以下命令。

```sh
uv run --locked python -m unittest tests.test_job_executors tests.test_background_jobs tests.test_execution_environment
uv run --locked python -m unittest tests.test_mcp_flow tests.test_mcp_assets tests.test_mcp_http
```

[双实例测试](../../../tests/test_dual_runtime.py)在本机 Harness 完整关闭后核对云端任务的终态与自动续答。各端通过[任务目录](../sessions.md#跨会话任务目录)独立提供当前账号的摘要。

[沙箱路由测试](../../../tests/test_background_jobs.py) 让模型切换环境后取消旧预览，核对新预览能拿到名额，旧预览的结果只送达一次。[执行器测试](../../../tests/test_job_executors.py) 覆盖跨账号或跨会话拒绝、取消时恰好完成、执行器离线和重启恢复。[执行环境测试](../../../tests/test_execution_environment.py) 在 Windows 上用真实 PowerShell 和模拟沙箱验证命令分发、前后台共享目录、任务卡片和排队后的环境选择。

[stdio 测试](../../../tests/test_mcp_flow.py)验证跨工具排队、子进程清理、进度日志和旧任务回查。[HTTP 测试](../../../tests/test_mcp_http.py)在回环地址验证认证、工具发现和独立的后台连接。

要验证本机大文件，预留约 1 GiB 临时空间，在 PowerShell 中运行以下用例。它会上传 501 MiB 模拟模型，用 MCP 工具分块复制，再核对结果文件的首尾字节。

```powershell
$env:MOEGAL_TEST_LARGE_MCP = "1"
uv run --locked python -m unittest tests.test_mcp_assets.MCPAssetTests.test_large_model_stream
Remove-Item Env:MOEGAL_TEST_LARGE_MCP
```

要核对真实节点，在已配置 Sandbox 的 PowerShell 中单独执行以下用例。它用一次性会话提交 `pwd` 和固定文本，核对工作目录为 `/workspace`、输出和日志一致，最后清理任务。

```powershell
$env:MOEGAL_TEST_LIVE_SANDBOX = "1"
uv run --locked python -m unittest tests.test_background_jobs.BackgroundChat.test_live_background_sandbox
Remove-Item Env:MOEGAL_TEST_LIVE_SANDBOX
```
