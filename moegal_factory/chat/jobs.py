"""Background command receipts, node reconciliation and per-request result delivery."""
import asyncio
import json
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, uuid5
from weakref import WeakValueDictionary
from zoneinfo import ZoneInfo

import httpx
from fastapi import HTTPException
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import DataCapabilityPart, OperatorSource
from ..harness.trajectory import RunTrace
from .task_search import search_tasks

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
                self.notify(row["session_id"])
            return row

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
    def __init__(self, queue, owner, key, tid, files, model, prompt, on_registered=None, *, timezone="UTC"):
        self.on_registered = on_registered
        self.queue, self.owner, self.key, self.tid = queue, owner, key, tid
        self.project = str(files.workspace_id) if files else None
        self.model, self.prompt = model, prompt
        self.zone = ZoneInfo(timezone)
        self.seen = {}
        self.occurrences = {}

    async def submit(self, command, description):
        if "\x00" in command or "\x00" in description or not command.strip() or not description.strip():
            return {"error": "请提供有效的命令和任务名称。"}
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

    async def list_tasks(self):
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
        return {key: value for key, value in groups.items() if key != "等待提交确认" or value}

    async def search_tasks(self, keywords=None, state=None, created_from=None, created_before=None, cursor=None):
        return await search_tasks(self.queue.pool, self.owner, self.key, self.zone, keywords, state, created_from,
                                  created_before, cursor)

    async def get_task_result(self, job_id: str, log_after: int | None = None) -> dict:
        try:
            if log_after is not None:
                logs = await self.queue.logs(self.owner, self.key, job_id, log_after)
                entries = logs["entries"][:4]
                return {"id": job_id, "entries": entries, "truncated": logs["truncated"],
                        "next_after": entries[-1]["seq"] if len(entries) < len(logs["entries"]) else None}
            task = task_view(await self.queue.scoped(self.owner, self.key, job_id))
            return {k: task[k] for k in ("id", "description", "state", "ended_by_user", "result")}
        except HTTPException as exc:
            return {"error": exc.detail}

    async def before_model_request(self, ctx, request_context):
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
        return request_context

