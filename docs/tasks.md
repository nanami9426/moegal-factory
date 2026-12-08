# 命令与后台任务

[项目 Wiki](README.md)

让鸽酱查看项目目录时，短命令的结果可以在本轮直接使用。导出动作、批量生成文件等耗时操作可以交给后台，关闭页面后任务仍会继续。两种工具都由 `sandbox.enabled` 启用。每条命令在离线 Linux 沙箱的 `/workspace` 中执行。[工具注册与使用说明](../moegal_factory/harness/tools.py)

| 工具 | 何时用 | 怎样得到结果 |
| --- | --- | --- |
| `run_command` | 本轮就需要结果的短命令，每条最长 60 秒 | 同一轮复用前台沙箱，返回退出码、标准输出、标准错误和截断标记。聊天里会出现执行记录。 |
| `submit_command` | 耗时的命令 | 提交后取得任务编号和回执，当前轮可以继续或结束。节点有空位就执行，容量已满则排队。 |
| `list_tasks` | 用户问「还在跑吗」 | 查询本会话活动任务，运行中任务可附最近输出。 |
| `search_tasks`、`get_task_result` | 用户询问以前的运行，或已知任务编号 | 先找候选，再按 ID 从 PostgreSQL 读取已保存的结果，或向节点分页读取日志。 |

项目聊天的前台和后台命令都能读写项目卷。前台取得独占租约后，本轮余下的项目文件操作通过 `run_command` 完成，回复结束时释放。上传原件在前后台沙箱的 `/workspace/user_upload/` 只读挂载，见[上传文件](uploads.md)。普通聊天的前台临时目录仅在本轮复用，每个后台任务则各有临时目录。配额、保留上限和节点恢复见 [Sandbox 运维文档](../sandbox_service/README.md)。

## 从提交到自动续答

Harness 先把提交记录写入 PostgreSQL，再用稳定的任务编号联系节点。提交回执丢失时，会用同一编号核对，节点可识别重复请求。排队任务拿到名额后，原会话可收到一次「已提交」通知。节点把任务队列与近期日志保存在 SQLite，Harness 轮询并保存结果快照。[提交与状态同步](../moegal_factory/chat/jobs.py) · [节点队列](../sandbox_service/jobs.py)

如果模型正在工作，`RunJobs.before_model_request` 在下一次请求前注入终态通知，其中有任务编号、状态、结果和原始提问。会话空闲时，Harness 可以唤醒原会话处理结果。展开页面中的任务行可查看日志或取消单个任务。从任务浮窗移除已结束的条目只改变列表显示，仍可回查已保存的结果。[会话调度](../moegal_factory/chat/service.py) · [任务接口](../moegal_factory/chat/routes.py) · [任务面板](../frontend/src/chat/task-panel.tsx)

## 找回上周导出的警告

例如，用户在 2026 年 12 月 7 日（周一）问「上周导出女主待机动作时，那个警告是什么？」。这次导出可能已经并入[旧任务概况](context.md#哪些内容会缩短)，上下文里只剩成功或失败的数量。Agent 仍可在**同一个会话**里完成以下查询。

1. 调用 `search_tasks`，参数如下。没有指定 `state`，因为成功退出的任务也可能写出警告。

   ```json
   {"keywords": ["女主", "待机"], "created_from": "2026-11-30", "created_before": "2026-12-07"}
   ```

2. 每个关键词都要出现在任务描述、命令或原始提问中。每页至多五条，返回任务 ID、描述、创建时间和状态，更多候选通过 `next_cursor` 翻页。日期按用户当地零点解释，包含起点、排除终点。网页提交浏览器的 IANA 时区，API 客户端可传 `timezone`（如 `Asia/Shanghai`），默认 UTC。
3. 若有两个同名导出，分别传候选 ID 给 `get_task_result(job_id)`，用时间和实际的 `stdout`、`stderr` 核对警告，再回答用户。要查节点仍保留的日志块，从 `log_after=0` 开始，用 `next_after` 取下一页。`truncated` 表示较早的日志已过期。查询已保存的结果不会重新执行导出。

[任务检索与分页](../moegal_factory/chat/task_search.py) · [作用域、取消与恢复测试](../tests/test_background_jobs.py) · [200 个历史任务中重启后找回警告的用例](../tests/test_compaction.py) · [任务面板浏览器测试](../frontend/tests/tasks.spec.ts)
