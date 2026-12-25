# 后台任务的取消、通知与历史回查

[Agent](README.md) · [沙箱执行节点](../sandbox/README.md) · [网页任务面板](../../frontend/tasks.md)

Agent 把耗时命令交给所选环境的执行器后，可以继续处理当前提问。Harness 里的 `RunJobs` 负责把任务和原会话对应起来，将执行结果送回模型。[任务调度器](../../../moegal_factory/jobs/queue.py) 管理生命周期，[执行器](../../../moegal_factory/jobs/executors.py) 负责提交、查询、取消和读取日志。短命令当场返回结果，执行方式见[命令在哪里执行](../../architecture.md#命令在哪里执行)。

| Agent 工具 | 适用场景 | 结果从哪里来 |
| --- | --- | --- |
| `submit_command` | 提交一次耗时命令 | Harness 登记后联系对应的执行器，返回任务编号和提交或排队回执。 |
| `list_tasks` | 用户问「还在跑吗」 | 查询本会话的活动任务，运行中的任务可附最近输出。 |
| `cancel_task` | 停止不再需要的后台任务 | 按任务编号请求原执行器取消，返回当前状态和已有结果。 |
| `search_tasks` | 按描述、状态或日期找历史任务 | Harness 在 PostgreSQL 中按会话筛选候选。 |
| `get_task_result` | 已知编号，核对退出码、警告或输出，也可等待任务结束 | 读取已保存的结果快照；`wait: true` 时在 Harness 等待；指定日志游标时，再向节点取一页日志。 |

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

**后台命令有独立的运行时限。** [云端沙箱](../../../sandbox_service/README.md)的 `background_seconds` 默认 3600 秒，[本机 Windows](../../../native_worker/README.md) 的 `timeout_seconds` 默认 600 秒。排队时间不计入命令运行时限。超时会终止执行，状态为 `timed_out`。下文的[等待超时](#等待耗时任务)只影响本次查询。

## 执行器与历史记录

普通聊天使用[执行环境设置](../../frontend/chat.md#选择执行环境)，项目聊天使用[项目的固定位置](../filesystem/README.md#本机与云端工作区)。模型使用同一个 `submit_command`，无需传入执行器。`RunJobs` 根据本轮保存的选择提交 Bash 或 PowerShell。环境变更后，已有任务仍通过原执行器查询、取消和读取日志。即使执行器离线，原会话也能读取持久化的结果快照。

后台命令与同一位置的前台命令共用[工作目录](../filesystem/README.md#本机与云端工作区)。在云端普通聊天提交 `printf 'done' > status.txt`，等后台任务完成后，在下一轮用 `read_file` 即可读取 `status.txt`。其他普通聊天看不到这个文件。

例如，在已有后台命令的聊天里问「上次导出报了什么警告？」。即使此时关掉 Sandbox，仍可用 `search_tasks` 找到任务，再调用 `get_task_result(job_id)` 读取快照。此时带 `log_after` 的请求会提示执行器不可用。

[注册表](../../../moegal_factory/jobs/registry.py) 把 `shell` 固定交给 `sandbox`，把 `windows.shell` 固定交给 `native`，并核对提交环境。两种命令类型都不能通过结构化任务入口提交。云端节点不论位于 WSL 还是远端服务器，都在沙箱里执行。

[数据库初始化](../../../moegal_factory/database.py) 为 `moegal_jobs` 增加 `kind`、`backend` 和 `payload`。旧记录按 `shell` 和 `sandbox` 处理，两种命令均从 `command` 读取。其他任务的参数保存在 `payload` 中，会话快照只展示类型、描述、执行状态和结果。重启后仅当任务类型和执行器标识都匹配时才会继续同步，找不到原执行器时保留任务。

## 统一任务结果与项目产物

[JobQueue](../../../moegal_factory/jobs/queue.py) 负责登记、路由和持久化。服务端工具调用 `RunJobs.submit_task(kind, payload, description)` 时，注册表核对任务类型和本轮环境，调度器检查会话、项目归属及任务位置是否与项目一致。注册执行器不会自动向模型添加工具。

本机普通聊天和项目共用[文件任务接口](../../../moegal_factory/workspaces/tasks.py)。在服务端工具中，可把一个任务已经核验的输出直接交给下一项任务。

```python
previous = await jobs.get_task_result(job_id)
if previous["state"] == "completed" and previous["result"].get("outputs"):
    model = previous["result"]["outputs"][0]
    await jobs.submit_task(
        "example.task", {"quality": "high"}, "继续处理",
        inputs=[model], output_directory="角色/导出",
    )
```

输入原件用 `{"upload_id": "附件 ID"}`。普通文件用工作区相对路径，可带文件版本。程序启动前核对原件归属和输入版本，按需创建普通输出目录，保留原来的工作区与执行环境。传入上一步的完整引用时，即使文件被同名替换也会拒绝处理。大文件由程序直接在磁盘读写，不经模型和任务数据库传输。

执行器通过 [ExecutorSnapshot](../../../moegal_factory/jobs/executors.py) 返回状态。运行中的快照可以附带 `progress` 百分比和 `stage` 阶段信息，`list_tasks` 和 `get_task_result` 都能读取。成功时 [TaskResult](../../../moegal_factory/jobs/results.py) 的 `result` 保存结构化数据，`outputs` 声明工作区文件。以下是专用程序的回执。

```json
{
  "result": {"needs_review": true, "warnings": ["请复核朝向。"]},
  "outputs": [{"path": "角色/导出/head.glb", "role": "model"}]
}
```

调度器在原工作区核验全部声明。只有指定目录内的普通文件才能进入快照。最终的 `result.outputs` 保存路径、用途、字节数 `size`、媒体类型 `media_type` 和版本 `version`。缺失、越界或重复的文件会导致 `state=failed`、`result.error_type=delivery` 和 `result.execution_completed=true`，不会把部分结果交给下一项任务。程序写入的文件留在工作区，隐藏任务也不会删除文件。

[任务面板](../../frontend/tasks.md#查看进度和输出文件)、Agent 查询和自动续答使用同一份快照。文件移动或删除后原路径失效，历史记录保留。删除普通聊天会清理该聊天的工作区，删除项目中的一条聊天仍保留共享文件，删除项目才清理整个项目。参见 [Native Worker 进程协议](../../../native_worker/README.md#专用程序的进程协议)和[大文件与跨任务复用测试](../../../tests/test_native_assets.py)。

### 兼容旧项目文本产物

旧项目程序可以继续返回 `artifacts`。例如下面的执行器回执包含一个待保存的文本文件。

```json
{
  "state": "completed",
  "result": {"count": 1},
  "artifacts": [{"name": "out.txt", "content": "示例"}]
}
```

调度器只在成功完成时处理显式产物。它校验项目归属，经文件服务新建 `artifacts/<任务 ID>/out.txt`。重试遇到相同内容时复用已有版本，不覆盖用户的改动。任务快照中的 `result.artifacts` 只包含已确认的 `path` 和 `version`，写入未确认时另有 `result.artifact_error`。没有声明产物时不会自动创建文件。沙箱命令仍可以直接操作挂载的项目卷。

新文件任务只需使用 `outputs`，不会创建固定的 `artifacts` 文件夹。旧回执的重试与冲突行为见[端到端测试](../../../tests/test_native_flow.py)。

## 从提交到自动续答

1. Harness 先把提交记录写入 PostgreSQL，再用稳定的任务编号联系执行器。本机任务确认运行状态已写入数据库后才启动，重启时不会重放已启动的进程。云端任务由沙箱节点接收。提交回执丢失后，Harness 用同一编号重试，节点可识别重复请求。排队任务拿到名额后，原会话可收到一次「已提交」通知。[提交与状态同步](../../../moegal_factory/jobs/queue.py) · [沙箱命令协议](../../../moegal_factory/jobs/sandbox.py) · [节点队列](../../../sandbox_service/jobs.py)
2. Harness 轮询执行器并保存结果快照。模型正在工作时，`RunJobs.before_model_request` 在下一次请求前注入终态通知，内容包括任务编号、执行环境、状态、结果和原始提问。会话空闲时，Harness 可以唤醒原会话，在原任务的执行环境中处理结果。[通知投递](../../../moegal_factory/chat/jobs.py) · [会话调度](../../../moegal_factory/chat/service.py) · [旧通知如何压缩](context.md#哪些内容会缩短)
3. 网页通过会话快照显示任务。Harness 的 `GET /sessions/{id}/tasks/{job}/logs` 按游标取日志，`DELETE /sessions/{id}/tasks/{job}` 请求取消单个任务。删除已结束任务的 `/list-entry` 只隐藏列表条目，历史结果仍可按 ID 查询。[任务接口](../../../moegal_factory/chat/routes.py)

### 等待耗时任务

当下一步依赖后台结果时，不必让模型反复查询：

```json
{"job_id":"00000000-0000-4000-8000-000000000200","wait":true,"timeout_seconds":30}
```

默认不等待；显式等待最长 60 秒，不消耗模型请求。连续三次查询状态不变的活动任务也会转为等待。超时不会取消任务，若没有其他有效工作，模型结束本轮并等待任务完成后自动唤醒。读取日志分页时不要同时传 `wait: true`。

模型已通过工具读到终态时，本轮不再注入相同通知；会话成功提交时一并确认终态已消费。若回复异常中断，任务仍可运行，但原轮次需要用户点击继续，不能用任务通知绕过中断恢复。

## 找回上周导出的警告

例如，用户在 2026 年 12 月 7 日（周一）问「上周导出女主待机动作时，那个警告是什么？」。这次导出可能已经并入[旧任务概况](context.md#哪些内容会缩短)，上下文里只剩成功或失败的数量。Agent 仍可在**同一个会话**里完成以下查询。

1. 调用 `search_tasks`，参数如下。没有指定 `state`，因为成功退出的任务也可能写出警告。

   ```json
   {"keywords": ["女主", "待机"], "created_from": "2026-11-30", "created_before": "2026-12-07"}
   ```

2. 每个关键词都要出现在任务描述、命令或原始提问中。每页至多五条，返回任务 ID、描述、创建时间和状态，更多候选通过 `next_cursor` 翻页。日期按用户当地零点解释，包含起点、排除终点。网页提交浏览器的 IANA 时区，API 客户端可传 `timezone`（如 `Asia/Shanghai`），默认 UTC。
3. 若有两个同名导出，分别传候选 ID 给 `get_task_result(job_id)`，用时间和实际的 `stdout`、`stderr` 核对警告，再回答用户。要查节点仍保留的日志块，从 `log_after=0` 开始，用 `next_after` 取下一页。`truncated` 表示较早的日志已过期。查询已保存的结果不会重新执行导出。

[任务检索与分页](../../../moegal_factory/chat/task_search.py) · [作用域、取消与恢复测试](../../../tests/test_background_jobs.py) · [200 个历史任务中重启后找回警告的用例](../../../tests/test_compaction.py)

## 验证分发与恢复

先[配置独立测试库](../../operations/deployment.md#开发验证)。在仓库根目录执行以下命令。

```sh
uv run --locked python -m unittest tests.test_job_executors tests.test_background_jobs tests.test_execution_environment tests.test_native_flow tests.test_native_assets
```

[沙箱路由测试](../../../tests/test_background_jobs.py) 让模型切换环境后取消旧预览，核对新预览能拿到名额，旧预览的结果只送达一次。[执行器测试](../../../tests/test_job_executors.py) 覆盖跨账号或跨会话拒绝、取消时恰好完成、执行器离线和重启恢复。[本机任务测试](../../../tests/test_native_flow.py) 验证取消排队项和运行中的进程。[执行环境测试](../../../tests/test_execution_environment.py) 在 Windows 上用真实 PowerShell 和模拟沙箱验证命令分发、前后台共享目录、任务卡片和排队后的环境选择。

要核对真实节点，在已配置 Sandbox 的 PowerShell 中单独执行以下用例。它用一次性会话提交 `pwd` 和固定文本，核对工作目录为 `/workspace`、输出和日志一致，最后清理任务。

```powershell
$env:MOEGAL_TEST_LIVE_SANDBOX = "1"
uv run --locked python -m unittest tests.test_background_jobs.BackgroundChat.test_live_background_sandbox
Remove-Item Env:MOEGAL_TEST_LIVE_SANDBOX
```
