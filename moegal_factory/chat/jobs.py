"""Background command receipts, node reconciliation and per-request result delivery."""
import asyncio
import json
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, uuid5
from weakref import WeakValueDictionary
from zoneinfo import ZoneInfo

import httpx
from fastapi import HTTPException
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import DataCapabilityPart, OperatorSource
from pydantic_ai.messages import ModelMessage, OperatorText, ModelRequest, ToolReturnPart, ToolCallPart
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.tools import RunContext, ToolDefinition
from typing import Any, Callable, Awaitable, TYPE_CHECKING
import asyncpg
from ..harness.trajectory import RunTrace
from ..harness.policy import ExecutionPaused, TaskWaitPart
from .task_search import search_tasks

if TYPE_CHECKING:
    from ..workspaces.client import WorkspaceFiles

ACTIVE = {"submitting", "queued", "starting", "running"}
TERMINAL = {"completed", "failed", "timed_out", "cancelled", "interrupted"}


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
        if isinstance(result := data.get("result"), dict):
            result.pop("stdout", None)
            stderr = result.pop("stderr", None)
            if data["state"] != "completed" and isinstance(stderr, str) and stderr.strip():
                result["stderr_tail"] = stderr.strip()[-256:]
        return replace(self, content=json.dumps(data, ensure_ascii=False, separators=(",", ":")))


def wake_id(job, stage=2):
    return str(uuid5(NAMESPACE_URL, f"moegal:task-event:{job}:{stage}"))


def rejection(response, *, submitting):
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    status = response.status_code
    if submitting and status == 404 and detail == "Not Found":
        reason = "沙箱节点缺少后台任务提交接口，请更新 Sandbox 服务。"
    elif isinstance(detail, str) and detail != "Not Found":
        reason = detail[:240]
    elif status == 422:
        reason = "沙箱拒绝了任务参数。"
        if isinstance(detail, list):
            fields = [str(item["loc"][-1])[:64] for item in detail if isinstance(item, dict) and item.get("loc")]
            if fields:
                reason += "请检查 " + "、".join(fields[:5]) + "。"
    else:
        reason = "沙箱拒绝了提交请求。" if submitting else "无法在沙箱节点找到此任务。"
    return {"phase": "submit" if submitting else "status", "http_status": status, "stderr": f"{reason}（HTTP {status}）"}


def task_view(row):
    snapshot = json.loads(row["snapshot"])
    return {"id": row["id"], "command": row["command"], "description": row["description"],
            "state": row["state"], "created": row["created"].timestamp(), "queued": snapshot.get("queued", False),
            "queued_at": snapshot.get("created") if snapshot.get("queued") else None,
            "admitted": snapshot.get("admitted"), "started": snapshot.get("started"),
            "list_hidden": row["list_hidden"], "ended_by_user": snapshot.get("ended_by_user", False),
            "cancel_requested": row["cancel_requested"], "result": snapshot.get("result")}


class JobQueue:
    def __init__(self, pool, client, notify, notice_position=None, trace=None):
        self.notice_position = notice_position
        self.trace = trace
        self.pool, self.client, self.notify = pool, client, notify
        self.locks = WeakValueDictionary()
        self.waiters = WeakValueDictionary()
        self.poll_slots = asyncio.Semaphore(8)

    async def rows(self, owner, key, *, pending_only=False):
        return await self.pool.fetch("""SELECT * FROM moegal_jobs WHERE owner=$1 AND session_id=$2 AND NOT discarded
                                        AND (NOT $3 OR delivered < 2) ORDER BY created,id""", owner, key, pending_only)

    async def refresh_pending(self, owner, key):
        rows = await self.rows(owner, key, pending_only=True)
        async def refresh(row):
            return await self.sync(row["id"]) if row["state"] in ACTIVE else row
        refreshed = await asyncio.gather(*(refresh(row) for row in rows))
        return [row for row in refreshed if row and not row["discarded"]]

    async def register(self, job, owner, key, tid, project, model, prompt, command, description):
        async with self.pool.acquire() as db, db.transaction():
            await db.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 1))", key)
            if await db.fetchval("SELECT 1 FROM moegal_deleted_sessions WHERE session_id=$1", key):
                raise HTTPException(410, "会话已删除。")
            if await db.fetchval("SELECT 1 FROM moegal_chat_stops WHERE session_id=$1 AND outcome='stopping'", key):
                raise HTTPException(409, "会话正在中止。")
            if project and not await db.fetchval("""SELECT 1 FROM workspaces WHERE id=$1 AND owner_id=$2
                                                    AND state='active' FOR SHARE""", project, owner):
                raise HTTPException(410, "项目已删除。")
            await db.execute("""INSERT INTO moegal_jobs(id,owner,session_id,turn_id,project,model,prompt,command,description)
                                VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9) ON CONFLICT DO NOTHING""",
                             job, owner, key, tid, project, model, prompt, command, description)

    async def sync(self, job):
        async with self.locks.setdefault(job, asyncio.Lock()), self.poll_slots:
            row = await self.pool.fetchrow("SELECT * FROM moegal_jobs WHERE id=$1", job)
            if not row or not (client := self.client()):
                return row
            path = f"/jobs/{row['owner']}/{job}"
            try:
                if row["cancel_requested"]:
                    params = {"discard": True, "session": row["session_id"]} if row["discarded"] else {}
                    response = await client.delete(path, params=params)
                elif row["state"] == "submitting":
                    response = await client.put(path, json={"session": row["session_id"], "project": row["project"],
                                                            "command": row["command"], "description": row["description"]})
                elif row["state"] in ACTIVE:
                    response = await client.get(path)
                else:
                    return row
                manual_stop = row["cancel_requested"] and not row["discarded"]
                if manual_stop and response.status_code in (404, 409, 410, 422):
                    # Only a node status can confirm how the command actually ended.
                    response = await client.get(path)
                    if response.status_code != 404 or row["state"] == "submitting":
                        response.raise_for_status()
                if response.status_code in (404, 409, 410, 422):
                    # A missing accepted job must never cause another execution.
                    snapshot = {**json.loads(row["snapshot"]), "state": "cancelled" if row["discarded"] else "failed",
                                "result": rejection(response, submitting=row["state"] == "submitting" and not row["cancel_requested"])}
                else:
                    response.raise_for_status()
                    snapshot = response.json()
                state = snapshot["state"]
                if manual_stop and state == "cancelled":
                    snapshot["ended_by_user"] = True
                if state not in ACTIVE | TERMINAL:
                    raise ValueError("Invalid sandbox state")
            except (httpx.HTTPError, ValueError, KeyError):
                # A lost response to PUT is ambiguous. The next poll uses the same id.
                return row
            if row["discarded"] and state in TERMINAL:
                await self.pool.execute("DELETE FROM moegal_jobs WHERE id=$1 AND discarded", job)
                return None
            if snapshot != json.loads(row["snapshot"]) or row["cancel_requested"]:
                notice = None
                if state in TERMINAL and row["notice"] is None:
                    position = self.notice_position(row["session_id"]) if self.notice_position else {}
                    notice = json.dumps({"at": datetime.now(UTC).isoformat(), **position})
                updated = await self.pool.fetchrow("""UPDATE moegal_jobs SET state=$2,snapshot=$3,notice=COALESCE(notice,$5),
                    cancel_requested=CASE WHEN $4 AND NOT discarded THEN false ELSE cancel_requested END
                    WHERE id=$1 AND state=$6 AND cancel_requested=$7 AND discarded=$8 RETURNING *""",
                    job, state, json.dumps(snapshot), state in TERMINAL, notice, row["state"], row["cancel_requested"], row["discarded"])
                if updated is None:
                    # A concurrent stop, completion or session deletion took precedence.
                    return await self.pool.fetchrow("SELECT * FROM moegal_jobs WHERE id=$1", job)
                if self.trace and row["state"] not in TERMINAL and state in TERMINAL and not updated["discarded"]:
                    trace = RunTrace(self.trace, row["session_id"], row["turn_id"], purpose="后台任务")
                    trace.note("job", row["description"], task_view(updated), job=row["id"], job_state=state)
                row = updated
                if event := self.waiters.get(job):
                    event.set()
                self.notify(row["session_id"])
            return row

    async def wait_terminal(
        self,
        owner: str,
        key: str,
        job: str,
        seconds: int,
    ) -> asyncpg.Record:
        """等待任务终态，不占用数据库连接、沙箱请求或会话编辑锁。

        Args:
            owner: 当前账号。
            key: 当前会话。
            job: 本会话已登记的任务 ID。
            seconds: 等待的最长秒数。
        """
        event = self.waiters.setdefault(job, asyncio.Event())
        deadline = asyncio.get_running_loop().time() + seconds
        while True:
            event.clear()
            row = await self.scoped(owner, key, job)
            if row["state"] in TERMINAL:
                return row
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return row
            # 监视器通常会唤醒等待者；短间隔重查也覆盖丢失通知、其他进程更新。
            try:
                await asyncio.wait_for(event.wait(), min(remaining, 1.0))
            except TimeoutError:
                pass

    async def scoped(self, owner, key, job):
        row = await self.pool.fetchrow("""SELECT * FROM moegal_jobs WHERE id=$1 AND owner=$2 AND session_id=$3
                                         AND NOT discarded""", job, owner, key)
        if not row:
            raise HTTPException(404, "任务不存在。")
        return row

    async def cancel(self, owner, key, job):
        changed = await self.pool.fetchval("""UPDATE moegal_jobs SET cancel_requested=true
            WHERE id=$1 AND owner=$2 AND session_id=$3 AND NOT discarded AND NOT cancel_requested
              AND state=ANY($4::text[]) RETURNING id""", job, owner, key, list(ACTIVE))
        if changed:
            self.notify(key)
            await self.sync(job)
        return task_view(await self.scoped(owner, key, job))

    async def hide_from_list(self, owner, key, job):
        hidden = await self.pool.fetchval("""UPDATE moegal_jobs SET list_hidden=true
            WHERE id=$1 AND owner=$2 AND session_id=$3 AND NOT discarded AND state=ANY($4::text[])
            RETURNING id""", job, owner, key, list(TERMINAL))
        if not hidden:
            await self.scoped(owner, key, job)
            raise HTTPException(409, "只能从列表移除已结束的任务。")
        self.notify(key)

    async def logs(self, owner, key, job, after=0, *, recent=False):
        row = await self.scoped(owner, key, job)
        if row["state"] == "submitting":
            return {"entries": [], "truncated": False}
        if not (client := self.client()):
            raise HTTPException(503, "沙箱不可用。")
        try:
            response = await client.get(f"/jobs/{owner}/{job}/logs", params={"after": after, "recent": recent})
            if response.status_code == 404 and row["state"] in TERMINAL:
                return {"entries": [], "truncated": False}
            response.raise_for_status()
            return response.json()
        except httpx.HTTPError:
            raise HTTPException(503, "暂时无法读取任务日志。") from None

    async def poll(self):
        rows = await self.pool.fetch("""SELECT id FROM moegal_jobs WHERE state IN ('submitting','queued','starting','running')
                                        OR cancel_requested ORDER BY created""")
        await asyncio.gather(*(self.sync(row["id"]) for row in rows))


class RunJobs(AbstractCapability):
    """面向模型的本轮任务工具和通知协调器。

    Args:
        queue: 持久化后台任务队列。
        owner: 当前账号。
        key: 当前会话 ID。
        tid: 当前轮次 ID。
        files: 当前项目的文件客户端（普通聊天为 None）。
        model: 任务唤醒时使用的模型 ID。
        prompt: 用户原始提问。
        on_registered: 登记任务后更新网页活动记录的回调。
        timezone: 用户当地 IANA 时区。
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
    ) -> None:
        self.on_registered = on_registered
        self.queue, self.owner, self.key, self.tid = queue, owner, key, tid
        self.project = str(files.workspace_id) if files else None
        self.model, self.prompt = model, prompt
        self.zone = ZoneInfo(timezone)
        self.seen = {}
        self.occurrences = {}
        self.poll_counts = {}
        self.list_signature = None
        self.list_count = 0
        self.waiting = set()
        self.yielding = False
        self.recovered_jobs: dict[str, str] = {}

    async def restore(self, messages: Sequence[ModelMessage]) -> None:
        """恢复已提交命令的序号及已消费的结果，避免恢复时重复提交。"""
        self.occurrences.clear()
        self.seen.clear()
        self.recovered_jobs.clear()
        for row in await self.queue.rows(self.owner, self.key):
            if row["turn_id"] == self.tid:
                command = row["command"]
                self.occurrences[command] = self.occurrences.get(command, 0) + 1
                self.recovered_jobs[command] = row["id"]
        for message in messages:
            if isinstance(message, ModelRequest):
                for part in message.parts:
                    if isinstance(part, TaskEvent):
                        self.seen[part.job_id] = max(self.seen.get(part.job_id, 0), part.stage)
                    if (isinstance(part, ToolReturnPart) and part.tool_name == "get_task_result"
                            and isinstance(part.content, dict) and part.content.get("state") in TERMINAL
                            and isinstance(part.content.get("id"), str)):
                        self.seen[part.content["id"]] = 2

    async def submit(self, command: str, description: str) -> dict:
        if "\x00" in command or "\x00" in description or not command.strip() or not description.strip():
            return {"error": "请提供有效的命令和任务名称。"}
        if job := self.recovered_jobs.get(command):
            if self.on_registered:
                await self.on_registered(job)
            task = task_view(await self.queue.scoped(self.owner, self.key, job))
            return {"id": job, "state": task["state"], "message": "此任务在恢复前已登记，请查询已有结果。"}
        count = self.occurrences.get(command, 0)
        self.occurrences[command] = count + 1
        job = str(uuid5(NAMESPACE_URL, json.dumps([self.owner, self.key, self.tid, command, count])))
        await self.queue.register(job, self.owner, self.key, self.tid, self.project, self.model, self.prompt,
                                  command, description.strip())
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
        if (failure := snapshot.get("result") or {}).get("phase") == "submit":
            return {"id": job, "message": "提交失败", "error": failure["stderr"]}
        if "queued" not in snapshot:
            return {"id": job, "message": "等待沙箱确认" if row["state"] == "submitting" else "提交失败"}
        return {"id": job, "message": "正在排队" if snapshot["queued"] else "已提交"}

    async def list_tasks(self) -> dict:
        groups = {"执行中": [], "排队中": [], "等待提交确认": []}
        for row in await self.queue.refresh_pending(self.owner, self.key):
            if row["state"] not in ACTIVE:
                continue
            task = task_view(row)
            item = {k: task[k] for k in ("id", "description", "created", "started", "state")}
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
        signature = tuple((item["id"], item["state"], item.get("recent_output", []))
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
            count = count + 1 if state == row["state"] else 1
            self.poll_counts[job_id] = row["state"], count
            if row["state"] in ACTIVE and (wait or count >= 3):
                row = await self.queue.wait_terminal(self.owner, self.key, job_id, max(1, min(60, timeout_seconds)))
                if row["state"] in ACTIVE:
                    self.waiting.add(job_id)
            task = task_view(row)
            if task["state"] in TERMINAL:
                self.waiting.discard(job_id)
                self.seen[job_id] = 2
            result = {k: task[k] for k in ("id", "description", "state", "ended_by_user", "result")}
            if job_id in self.waiting:
                result["message"] = "任务仍在运行；Harness 将在任务结束后自动通知，请结束本轮等待。"
            return result
        except HTTPException as exc:
            return {"error": exc.detail}

    async def before_model_request(
        self, ctx: RunContext[None], request_context: ModelRequestContext,
    ) -> ModelRequestContext:
        for row in await self.queue.refresh_pending(self.owner, self.key):
            task = task_view(row)
            delivered = max(self.seen.get(row["id"], 0), row["delivered"])
            updates = []
            if delivered < 1 and not task["ended_by_user"] and (task["queued"] or row["confirm_later"]) and task["admitted"]:
                updates.append((1, {"message": "已提交"}))
            if delivered < 2 and task["state"] in TERMINAL:
                outcome = {"state": task["state"], "result": task["result"], "original_request": row["prompt"]}
                if task["ended_by_user"]:
                    outcome.update(ended_by="user", message="用户已手动结束此任务。")
                updates.append((2, outcome))
            for stage, value in updates:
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

