"""协调本轮的任务提交、取消、结果查询与通知投递。"""
import json
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import DataCapabilityPart, OperatorSource
from pydantic_ai.messages import ModelMessage, OperatorText, ModelRequest, ToolReturnPart, ToolCallPart
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.tools import RunContext, ToolDefinition
from typing import Any, Callable, Awaitable, TYPE_CHECKING

from ..environment import COMMAND_KINDS, ExecutionEnvironment, command_kind
from ..jobs.executors import JobRequest
from ..jobs.queue import ACTIVE, TERMINAL, JobQueue, request_from_row, task_view
from ..jobs.results import check_task_json
from ..harness.policy import ExecutionPaused, TaskWaitPart
from .task_search import search_tasks

if TYPE_CHECKING:
    from ..workspaces.client import WorkspaceFiles


@dataclass(kw_only=True)
class TaskEvent(DataCapabilityPart[str], namespace="moegal", tag="background_task", attributes=("job_id", "stage")):
    job_id: str
    stage: int

    def terminal_result(self) -> dict | None:
        try:
            data = json.loads(self.content)
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict) or not isinstance(data.get("state"), str) or data["state"] not in TERMINAL:
            return None
        return data

    def compact_result(self) -> "TaskEvent":
        """Keep the outcome and structured result fields; the snapshot holds the original output."""
        data = self.terminal_result()
        if data is None:
            return self
        data.pop("original_request", None)
        data["compacted"] = True
        if data.get("kind", "shell") in COMMAND_KINDS and isinstance(result := data.get("result"), dict):
            result.pop("stdout", None)
            stderr = result.pop("stderr", None)
            if data["state"] != "completed" and isinstance(stderr, str) and stderr.strip():
                result["stderr_tail"] = stderr.strip()[-256:]
        return replace(self, content=json.dumps(data, ensure_ascii=False, separators=(",", ":")))


def wake_id(job: str, stage: int = 2) -> str:
    return str(uuid5(NAMESPACE_URL, f"moegal:task-event:{job}:{stage}"))


def terminal_tool_job_id(part: object) -> str | None:
    """提取模型已通过工具读到终态的任务编号，恢复和提交会话时共用。"""
    if not isinstance(part, ToolReturnPart) or part.tool_name not in {"get_task_result", "cancel_task"}:
        return None
    data = part.content
    if isinstance(data, dict) and data.get("state") in TERMINAL and isinstance(data.get("id"), str):
        return data["id"]
    return None


def _identity(kind: str, payload: dict[str, Any]) -> tuple[str, str]:
    # JSONB 会重排对象字段。统一序列化规则，避免同一请求在重启后被当成新任务。
    if kind == "shell":
        return kind, payload["command"]
    return kind, json.dumps(payload, sort_keys=True, allow_nan=False, separators=(",", ":"))


class RunJobs(AbstractCapability):
    """面向模型的本轮任务工具和通知协调器。

    Args:
        queue: 持久化后台任务队列。
        owner: 当前账号。
        key: 当前会话 ID。
        tid: 当前轮次 ID。
        files: 本轮工作区客户端，仅项目工作区给任务传入项目 ID。
        model: 任务唤醒时使用的模型 ID。
        prompt: 用户原始提问。
        on_registered: 登记任务后更新网页活动记录的回调。
        timezone: 用户当地 IANA 时区。
        environment: 提问接纳时的执行环境。
    """
    def __init__(
        self,
        queue: JobQueue,
        owner: str,
        key: str,
        tid: str,
        files: "WorkspaceFiles | None",
        model: str,
        prompt: str,
        on_registered: Callable[[str], Awaitable[None]] | None = None,
        *,
        timezone: str = "UTC",
        environment: ExecutionEnvironment = "sandbox",
    ) -> None:
        self.environment = environment
        self.on_registered = on_registered
        self.queue, self.owner, self.key, self.tid = queue, owner, key, tid
        self.project = str(files.project_id) if files and files.project_id else None
        self.model, self.prompt = model, prompt
        self.zone = ZoneInfo(timezone)
        self.seen = {}
        self.occurrences: dict[tuple[str, str], int] = {}
        self.poll_counts = {}
        self.list_signature = None
        self.list_count = 0
        self.waiting = set()
        self.yielding = False
        self.recovered_jobs: dict[tuple[str, str], str] = {}

    async def restore(self, messages: Sequence[ModelMessage]) -> None:
        """恢复已提交任务的序号及已消费的结果，避免恢复时重复提交。"""
        self.occurrences.clear()
        self.seen.clear()
        self.recovered_jobs.clear()
        for row in await self.queue.rows(self.owner, self.key):
            if row["turn_id"] == self.tid:
                request = request_from_row(row)
                identity = _identity(request.kind, request.payload)
                self.occurrences[identity] = self.occurrences.get(identity, 0) + 1
                self.recovered_jobs[identity] = request.id
        for message in messages:
            if isinstance(message, ModelRequest):
                for part in message.parts:
                    if isinstance(part, TaskEvent):
                        self.seen[part.job_id] = max(self.seen.get(part.job_id, 0), part.stage)
                    if job_id := terminal_tool_job_id(part):
                        self.seen[job_id] = 2

    async def submit(self, command: str, description: str) -> dict:
        if "\x00" in command or "\x00" in description or not command.strip() or not description.strip():
            return {"error": "请提供有效的命令和任务名称。"}
        return await self._submit(command_kind(self.environment), {"command": command}, description)

    def can_submit(self, kind: str) -> bool:
        """检查当前账号和项目是否可用服务端指定的任务类型。"""
        return self.queue.executors.allows(kind, self.owner, self.project, self.environment)

    async def submit_task(
        self,
        kind: str,
        payload: dict[str, Any],
        description: str,
        *,
        inputs: list[dict[str, Any]] | None = None,
        output_directory: str | None = None,
    ) -> dict:
        """供服务端的专用工具提交结构化任务，不向模型开放通用派发入口。

        Args:
            kind: 工具指定的非命令任务类型。
            payload: 专用工具校验过的 JSON 参数。
            description: 给用户看的任务名称。
            inputs: 待工作区核验的输入文件引用。上传原件使用 upload_id。
            output_directory: 结果文件相对目录，空字符串为工作区根。
        """
        if kind in COMMAND_KINDS:
            return {"error": "命令只能通过当前环境的命令工具提交。"}
        if not description.strip() or "\x00" in description or not isinstance(payload, dict):
            return {"error": "请提供有效的任务参数和名称。"}
        # MCP 的原始参数名由服务定义。即使没有文件也单独保存，避免与队列内部字段撞名。
        if kind.startswith("mcp.") or inputs is not None or output_directory is not None:
            payload = {
                "workspace_task": {
                    "parameters": payload, "inputs": inputs if inputs is not None else [],
                    "output_directory": output_directory if output_directory is not None else "",
                },
            }
        try:
            check_task_json(payload)
        except ValueError as exc:
            return {"error": str(exc)}
        return await self._submit(kind, payload, description)

    async def _submit(self, kind: str, payload: dict[str, Any], description: str) -> dict:
        identity = _identity(kind, payload)
        if job := self.recovered_jobs.get(identity):
            if self.on_registered:
                await self.on_registered(job)
            task = task_view(await self.queue.scoped(self.owner, self.key, job))
            return {"id": job, "state": task["state"], "message": "此任务在恢复前已登记，请查询已有结果。"}
        if not self.can_submit(kind):
            return {"error": "未启用该任务的执行器。"}
        count = self.occurrences.get(identity, 0)
        self.occurrences[identity] = count + 1
        # 保留旧版命令的编号算法，结构化任务用数组区分类型，不能与命令字符串重名。
        token = identity[1] if kind == "shell" else identity
        job = str(uuid5(NAMESPACE_URL, json.dumps([self.owner, self.key, self.tid, token, count])))
        request = JobRequest(job, self.owner, self.key, self.project, kind, description.strip(), payload)
        await self.queue.register(
            request, tid=self.tid, model=self.model, prompt=self.prompt, environment=self.environment,
        )
        if self.on_registered:
            await self.on_registered(job)
        row = await self.queue.sync(job)
        if row and row["state"] == "submitting":
            row = await self.queue.sync(job)
        if not row or row["discarded"]:
            return {"error": "会话已删除。"}
        if row["state"] == "submitting":
            await self.queue.pool.execute("UPDATE moegal_jobs SET confirm_later=true WHERE id=$1", job)
        snapshot = json.loads(row["snapshot"])
        if row["state"] == "failed" and (failure := snapshot.get("result") or {}).get("phase") == "submit":
            reason = failure.get("stderr") or failure.get("message") or "执行器拒绝了任务。"
            return {"id": job, "message": "提交失败", "error": reason}
        if row["state"] == "submitting":
            return {"id": job, "message": "等待执行器确认"}
        return {"id": job, "message": "正在排队" if snapshot.get("queued", row["state"] == "queued") else "已提交"}

    async def list_tasks(self) -> dict:
        groups = {"执行中": [], "排队中": [], "等待提交确认": []}
        for row in await self.queue.refresh_pending(self.owner, self.key):
            if row["state"] not in ACTIVE:
                continue
            task = task_view(row)
            item = {k: task[k] for k in (
                "id", "description", "created", "started", "state", "execution_environment", "cancel_requested",
            )}
            item.update({k: task[k] for k in ("progress", "stage") if k in task})
            if task["started"]:
                item["elapsed_seconds"] = max(0, int(time.time() - task["started"]))
                try:
                    logs = await self.queue.logs(self.owner, self.key, task["id"], recent=True)
                    item["recent_output"] = [{**line, "content": line["content"][-512:]} for line in logs["entries"][-4:]]
                except HTTPException:
                    item["recent_output"] = []
            group = {"submitting": "等待提交确认", "queued": "排队中"}.get(task["state"], "执行中")
            groups[group].append(item)
        # elapsed_seconds 不是任务进展；状态或新日志才会重置等待计数。
        signature = tuple((item["id"], item["state"], item["cancel_requested"], item.get("recent_output", []),
                           item.get("progress"), item.get("stage"))
                          for group in groups.values() for item in group)
        self.list_count = self.list_count + 1 if signature == self.list_signature else 1
        self.list_signature = signature
        if signature and self.list_count >= 3:
            row = await self.queue.wait_terminal(self.owner, self.key, signature[0][0], 30)
            if row["state"] in ACTIVE:
                self.waiting.add(row["id"])
            else:
                return await self.list_tasks()
        result = {key: value for key, value in groups.items() if key != "等待提交确认" or value}
        if self.waiting:
            result["提示"] = "任务仍在运行；请结束本轮等待完成通知。"
        return result

    async def search_tasks(self, keywords=None, state=None, created_from=None, created_before=None, cursor=None):
        return await search_tasks(self.queue.pool, self.owner, self.key, self.zone, keywords, state, created_from,
                                  created_before, cursor)

    def _task_result(self, task: dict[str, Any]) -> dict[str, Any]:
        """生成查询或取消回执，只有模型拿到最终结果后才跳过后续通知。

        Args:
            task: 通过账号和会话归属校验的任务快照。
        """
        job_id = task["id"]
        result = {k: task[k] for k in (
            "id", "description", "state", "execution_environment", "cancel_requested", "ended_by", "ended_by_user", "result",
        )}
        result.update({k: task[k] for k in ("progress", "stage") if k in task})
        if task["state"] in TERMINAL:
            self.waiting.discard(job_id)
            self.seen[job_id] = 2
        elif task["cancel_requested"]:
            result["message"] = "已登记取消请求，执行器尚未确认任务结束。无需重复取消。"
        elif job_id in self.waiting:
            result["message"] = "任务仍在运行；Harness 将在任务结束后自动通知，请结束本轮等待。"
        return result

    async def cancel_task(self, job_id: str) -> dict[str, Any]:
        """请求原执行器取消本会话的单个任务，保留已经产生的结果。

        Args:
            job_id: 提交回执或任务列表中的任务编号。
        """
        try:
            task = await self.queue.cancel(self.owner, self.key, job_id, requested_by="agent")
        except HTTPException as exc:
            return {"error": exc.detail}
        return self._task_result(task)

    async def get_task_result(
        self,
        job_id: str,
        log_after: int | None = None,
        wait: bool = False,
        timeout_seconds: int = 30,
    ) -> dict:
        try:
            if log_after is not None:
                if wait:
                    return {"error": "等待终态与日志分页请分别调用。"}
                logs = await self.queue.logs(self.owner, self.key, job_id, log_after)
                entries = logs["entries"][:4]
                return {"id": job_id, "entries": entries, "truncated": logs["truncated"],
                        "next_after": entries[-1]["seq"] if len(entries) < len(logs["entries"]) else None}
            row = await self.queue.scoped(self.owner, self.key, job_id)
            state, count = self.poll_counts.get(job_id, (None, 0))
            snapshot = json.loads(row["snapshot"])
            signature = (row["state"], snapshot.get("progress"), snapshot.get("stage"))
            count = count + 1 if state == signature else 1
            self.poll_counts[job_id] = signature, count
            if row["state"] in ACTIVE and (wait or count >= 3):
                row = await self.queue.wait_terminal(self.owner, self.key, job_id, max(1, min(60, timeout_seconds)))
                if row["state"] in ACTIVE:
                    self.waiting.add(job_id)
            return self._task_result(task_view(row))
        except HTTPException as exc:
            return {"error": exc.detail}

    async def before_model_request(
        self, ctx: RunContext[None], request_context: ModelRequestContext,
    ) -> ModelRequestContext:
        for row in await self.queue.refresh_pending(self.owner, self.key):
            task = task_view(row)
            delivered = max(self.seen.get(row["id"], 0), row["delivered"])
            updates = []
            if (delivered < 1 and not task["cancel_requested"] and not task["ended_by"]
                    and (task["queued"] or row["confirm_later"]) and task["admitted"]):
                updates.append((1, {"message": "已提交"}))
            if delivered < 2 and task["state"] in TERMINAL:
                outcome = {"state": task["state"], "result": task["result"], "original_request": row["prompt"]}
                if task["ended_by_user"]:
                    outcome.update(ended_by="user", message="用户已手动结束此任务。")
                elif task["ended_by"] == "agent":
                    outcome.update(ended_by="agent", message="Agent 已取消此任务。")
                updates.append((2, outcome))
            for stage, value in updates:
                value["execution_environment"] = task["execution_environment"]
                if task["kind"] != "shell":
                    value["kind"] = task["kind"]
                content = json.dumps({"description": row["description"], **value}, ensure_ascii=False)
                ctx.enqueue(TaskEvent(job_id=row["id"], stage=stage, source=OperatorSource(), content=content))
                self.seen[row["id"]] = stage
            if task["state"] in TERMINAL:
                self.waiting.discard(row["id"])
        if self.waiting:
            self.yielding = True
            ctx.enqueue(TaskWaitPart(content=OperatorText("后台任务仍在运行。请说明当前进度，结束本轮；任务完成会自动续答。"),
                                     source=OperatorSource(), scope="request"))
            return replace(request_context, model_settings={**(request_context.model_settings or {}), "tool_choice": "none"})
        self.yielding = False
        return request_context

    async def wrap_tool_execute(
        self,
        ctx: RunContext[None],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: dict[str, Any],
        handler: Callable[[dict[str, Any]], Awaitable[Any]],
    ) -> Any:
        if self.yielding:
            # 上游即使没有遵守 tool_choice，也不得在让出轮次时继续执行副作用。
            raise ExecutionPaused("等待后台任务时模型仍尝试调用工具。")
        result = await handler(args)
        if call.tool_name not in {"get_task_result", "list_tasks"} and not (
            isinstance(result, dict) and (result.get("error") or result.get("status") in ("failed", "interrupted"))
        ):
            self.poll_counts.clear()
            self.list_count = 0
            self.waiting.clear()
        return result

