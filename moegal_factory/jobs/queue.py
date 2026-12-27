"""后台任务登记、执行器分发、状态持久化和等待。"""

import asyncio
import json
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Literal
from weakref import WeakValueDictionary

import asyncpg
from fastapi import HTTPException

from filesystem_service.contracts import WorkspaceError
from ..environment import COMMAND_KINDS, ExecutionEnvironment, job_environment
from ..workspaces.store import Workspaces, register_session_directory
from .executors import ExecutorSnapshot, ExecutorUnavailable, JobExecutor, JobRejected, JobRequest
from .managed import log_page
from .registry import ExecutorRegistry
from .results import publish, verify_outputs

ACTIVE = {"submitting", "queued", "starting", "running"}
TERMINAL = {"completed", "failed", "timed_out", "cancelled", "interrupted"}
logger = logging.getLogger(__name__)


def request_from_row(row: asyncpg.Record) -> JobRequest:
    """从已登记的记录还原任务。升级前的命令继续沿用原 command 列。"""
    payload = {"command": row["command"]} if row["kind"] in COMMAND_KINDS else json.loads(row["payload"])
    previous = None
    if row["kind"] != "shell" and row["state"] != "submitting":
        previous = ExecutorSnapshot.model_validate({**json.loads(row["snapshot"]), "state": row["state"]})
    return JobRequest(
        id=row["id"],
        owner=row["owner"],
        session_id=row["session_id"],
        project=row["project"],
        kind=row["kind"],
        description=row["description"],
        payload=payload,
        previous=previous,
    )


def cancellation_actor(snapshot: dict) -> str | None:
    """旧快照只记录了用户手动结束的标记。"""
    return "user" if snapshot.get("ended_by_user") else snapshot.get("ended_by")


def task_view(row: asyncpg.Record) -> dict:
    snapshot = json.loads(row["snapshot"])
    ended_by = cancellation_actor(snapshot)
    return {
        "id": row["id"],
        "kind": row.get("kind", "shell"),
        "execution_environment": job_environment(row),
        "command": row["command"],
        "description": row["description"],
        "state": row["state"],
        "created": row["created"].timestamp(),
        "queued": snapshot.get("queued", False),
        "queued_at": snapshot.get("created") if snapshot.get("queued") else None,
        "admitted": snapshot.get("admitted"),
        "started": snapshot.get("started"),
        **{key: snapshot[key] for key in ("progress", "stage") if key in snapshot},
        "list_hidden": row["list_hidden"],
        "ended_by": ended_by,
        "ended_by_user": ended_by == "user",
        "cancel_requested": row["cancel_requested"],
        "result": snapshot.get("result"),
    }


class JobQueue:
    """把任务交给登记的执行器并维护可恢复的状态快照。

    Args:
        pool: 保存任务与会话的连接池。
        executors: 按服务端登记的任务类型选择执行器。
        notify: 任务状态变化时通知对应会话。
        notice_position: 获取终态通知在对话中的显示位置。
        on_terminal: 任务首次进入终态后的轨迹回调。
        workspaces: 核实工作区文件引用并保存旧项目文本产物。
    """

    def __init__(
        self,
        pool: asyncpg.Pool,
        executors: ExecutorRegistry,
        notify: Callable[[str], None],
        notice_position: Callable[[str], dict] | None = None,
        on_terminal: Callable[[asyncpg.Record], None] | None = None,
        *,
        workspaces: Workspaces | None = None,
    ) -> None:
        self.pool = pool
        self.executors = executors
        self.notify = notify
        self.notice_position = notice_position
        self.on_terminal = on_terminal
        self.workspaces = workspaces
        self.locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self.waiters: WeakValueDictionary[str, asyncio.Event] = WeakValueDictionary()
        self.poll_slots = asyncio.Semaphore(8)

    async def available(
        self, owner: str, key: str, project: str | None = None, environment: ExecutionEnvironment = "sandbox",
    ) -> bool:
        """没有启用执行器时，已有任务的会话仍可读取快照、消费通知。"""
        if self.executors.available(owner, project, environment):
            return True
        return await self.pool.fetchval(
            "SELECT EXISTS(SELECT 1 FROM moegal_jobs WHERE owner=$1 AND session_id=$2 AND NOT discarded)",
            owner, key,
        )

    async def rows(self, owner: str, key: str, *, pending_only: bool = False) -> list[asyncpg.Record]:
        return await self.pool.fetch("""SELECT * FROM moegal_jobs WHERE owner=$1 AND session_id=$2 AND NOT discarded
                                        AND (NOT $3 OR delivered < 2) ORDER BY created,id""", owner, key, pending_only)

    async def recent(self, owner: str) -> list[asyncpg.Record]:
        """按账号查询最多 50 个可见任务，进行中的排在前面。

        Args:
            owner: 已通过当前 Harness 身份验证的用户。
        """
        return await self.pool.fetch(
            """SELECT j.id,j.session_id,j.project AS workspace_id,j.description,j.state,j.created,
                      j.snapshot->>'progress' AS progress,j.cancel_requested
               FROM moegal_jobs j JOIN moegal_conv_records c
                 ON c.conversation_id=j.session_id AND c.scope=j.owner
               WHERE j.owner=$1 AND NOT j.discarded AND NOT j.list_hidden
               ORDER BY (j.state=ANY($2::text[])) DESC,j.created DESC,j.id LIMIT 50""",
            owner, list(ACTIVE),
        )

    async def refresh_pending(self, owner: str, key: str) -> list[asyncpg.Record]:
        rows = await self.rows(owner, key, pending_only=True)
        async def refresh(row: asyncpg.Record) -> asyncpg.Record | None:
            return await self.sync(row["id"]) if row["state"] in ACTIVE else row
        refreshed = await asyncio.gather(*(refresh(row) for row in rows))
        return [row for row in refreshed if row and not row["discarded"]]

    async def register(
        self,
        request: JobRequest,
        *,
        tid: str,
        model: str,
        prompt: str,
        environment: ExecutionEnvironment = "sandbox",
    ) -> None:
        """先校验会话和项目，在执行器收到任务前持久化路由及参数。

        Args:
            request: 已由工具按任务类型构造的请求。
            tid: 提交任务的轮次 ID。
            model: 任务完成后续答所用的模型。
            prompt: 原始提问，只保存在 Harness。
            environment: 本轮提问接纳时用户选择的执行环境。
        """
        backend = self.executors.backend_for(request.kind)
        if backend is None:
            raise HTTPException(503, "未启用该任务的执行器。")
        if not self.executors.allows(request.kind, request.owner, request.project, environment):
            raise HTTPException(403, "当前执行环境或项目无法使用此任务类型。")
        owner, key, project = request.owner, request.session_id, request.project
        shell = request.kind in COMMAND_KINDS
        command = request.payload["command"] if shell else ""
        payload = json.dumps({} if shell else request.payload, allow_nan=False)
        async with self.pool.acquire() as db, db.transaction():
            await db.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 1))", key)
            if await db.fetchval("SELECT 1 FROM moegal_deleted_sessions WHERE session_id=$1", key):
                raise HTTPException(410, "会话已删除。")
            if await db.fetchval("SELECT 1 FROM moegal_chat_stops WHERE session_id=$1 AND outcome='stopping'", key):
                raise HTTPException(409, "会话正在中止。")
            if project:
                location = await db.fetchval(
                    """SELECT execution_environment FROM workspaces WHERE id=$1 AND owner_id=$2
                       AND state='active' FOR SHARE""", project, owner,
                )
                if not location:
                    raise HTTPException(410, "项目已删除。")
                if location != environment:
                    raise HTTPException(409, "任务执行环境与项目位置不一致。")
            elif shell or backend.startswith("mcp."):
                # 后台任务即使从未上传过附件，也会单独创建持久化工作区。
                await register_session_directory(db, owner, key, environment)
            await db.execute(
                """INSERT INTO moegal_jobs(
                       id,owner,session_id,turn_id,project,model,prompt,command,description,
                       backend,kind,payload,execution_environment)
                   VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13) ON CONFLICT DO NOTHING""",
                request.id, owner, key, tid, project, model, prompt, command, request.description,
                backend, request.kind, payload, environment,
            )

    async def _snapshot(self, row: asyncpg.Record, executor: JobExecutor | None) -> dict | None:
        """按持久化路由同步一次，暂时失联时等待同编号重试。

        Args:
            row: 当前任务的持久化记录。
            executor: 与原始执行器、工具类型及位置均匹配的执行器，未登记时为空。
        """
        environment = job_environment(row)
        if executor is None:
            # MCP 调用归原 Harness 所有。服务已撤下或改换位置，不能冒险重放可能有副作用的工具。
            if row["backend"].startswith("mcp.") and (row["state"] in ACTIVE or row["discarded"]):
                return {
                    **json.loads(row["snapshot"]), "state": "interrupted", "finished": time.time(),
                    "result": {"message": "原 MCP 服务或工具已停用，或执行环境已变更。请核对后重新提交。"},
                }
            return None
        request = request_from_row(row)
        submitting = row["state"] == "submitting"
        try:
            if row["cancel_requested"]:
                snapshot = await executor.cancel(request, discard=row["discarded"], submitting=submitting)
            elif submitting:
                snapshot = await executor.submit(request)
            elif row["state"] in ACTIVE:
                snapshot = await executor.status(request)
            else:
                return None
        except JobRejected as exc:
            snapshot = {
                **json.loads(row["snapshot"]),
                "state": "cancelled" if row["discarded"] else "failed",
                "result": exc.result,
            }
        # 不允许已接收的任务退回 submitting，避免下次轮询重新提交。
        response = ExecutorSnapshot.model_validate(snapshot)
        if response.state not in ACTIVE | TERMINAL or response.state == "submitting":
            raise ValueError("无效的执行器状态。")
        if response.id is not None and response.id != request.id:
            raise ValueError("执行器返回了其他任务的回执。")
        snapshot = response.model_dump(exclude_unset=True, exclude={"artifacts", "outputs"})
        result = response.result or {}
        # 任意执行器都只能声明输出，不能绕过工作区校验伪造已核实的引用。
        if "outputs" in result or (response.outputs and response.artifacts):
            snapshot.update(state="failed", result={
                "message": "执行器返回了无效的文件声明。", "error_type": "execution",
            })
            return snapshot
        if response.outputs and response.state == "completed" and not row["discarded"]:
            try:
                if not self.workspaces:
                    raise WorkspaceError(503, "任务工作区不可用。")
                files = await self.workspaces.for_task(
                    request.owner, request.session_id, request.project, environment,
                )
                task = request.workspace_task
                outputs = await verify_outputs(files, response.outputs, task.output_directory if task else "")
                snapshot["result"] = {**result, "outputs": outputs}
            except WorkspaceError as exc:
                # 已退出的进程不能因交付失败而重新启动，也不登记部分结果。
                snapshot.update(state="failed", result={
                    **result, "error_type": "delivery", "execution_completed": True,
                    "message": f"程序已完成，结果文件交付失败。{exc}",
                })
            return snapshot
        if response.artifacts and response.state == "completed" and not row["discarded"]:
            snapshot["result"] = await publish(
                self.workspaces, request.owner, request.project, request.id, response,
                environment=environment,
            )
        if row["cancel_requested"] and not row["discarded"]:
            # 整段聊天中止及旧版请求均由用户发起。取消期间自然完成时不标记结束人。
            actor = json.loads(row["snapshot"]).get("cancel_requested_by", "user")
            if response.state in ACTIVE:
                snapshot["cancel_requested_by"] = actor
            elif response.state == "cancelled":
                snapshot["ended_by"] = actor
        return snapshot

    async def sync(self, job: str) -> asyncpg.Record | None:
        """同一编号串行同步，写回前再核对有无并发取消或删除。"""
        async with self.locks.setdefault(job, asyncio.Lock()), self.poll_slots:
            row = await self.pool.fetchrow("SELECT * FROM moegal_jobs WHERE id=$1", job)
            if not row:
                return None
            try:
                executor = self.executors.resolve(row["backend"], row["kind"], job_environment(row))
                snapshot = await self._snapshot(row, executor)
                if snapshot is None:
                    return row
                serialized = json.dumps(snapshot, allow_nan=False)
            except ExecutorUnavailable:
                return row
            except Exception as exc:
                # 一个执行器的异常或损坏回执不能打断其他任务的轮询、续答或会话读取。
                logger.warning("任务 %s 的执行器 %s 未返回有效状态 (%s)", job, row["backend"], type(exc).__name__)
                return row
            state = snapshot["state"]
            if row["discarded"] and state in TERMINAL:
                await self.pool.execute("DELETE FROM moegal_jobs WHERE id=$1 AND discarded", job)
                if executor is not None:
                    self.executors.committed(row["backend"], job, state)
                return None
            if snapshot != json.loads(row["snapshot"]) or row["cancel_requested"]:
                notice = None
                if state in TERMINAL and row["notice"] is None:
                    position = self.notice_position(row["session_id"]) if self.notice_position else {}
                    notice = json.dumps({"at": datetime.now(UTC).isoformat(), **position})
                updated = await self.pool.fetchrow(
                    """UPDATE moegal_jobs SET state=$2,snapshot=$3,notice=COALESCE(notice,$5),
                       cancel_requested=CASE WHEN $4 AND NOT discarded THEN false ELSE cancel_requested END
                       WHERE id=$1 AND state=$6 AND cancel_requested=$7 AND discarded=$8 RETURNING *""",
                    job, state, serialized, state in TERMINAL, notice, row["state"],
                    row["cancel_requested"], row["discarded"],
                )
                if updated is None:
                    # 保留并发中止、完成或删除操作已经写入的状态。
                    return await self.pool.fetchrow("SELECT * FROM moegal_jobs WHERE id=$1", job)
                if executor is not None:
                    self.executors.committed(row["backend"], job, state)
                if self.on_terminal and row["state"] not in TERMINAL and state in TERMINAL and not updated["discarded"]:
                    self.on_terminal(updated)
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
        """等待任务终态，不占用数据库连接、执行器请求或会话编辑锁。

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

    async def scoped(self, owner: str, key: str, job: str) -> asyncpg.Record:
        row = await self.pool.fetchrow("""SELECT * FROM moegal_jobs WHERE id=$1 AND owner=$2 AND session_id=$3
                                         AND NOT discarded""", job, owner, key)
        if not row:
            raise HTTPException(404, "任务不存在。")
        return row

    async def cancel(
        self,
        owner: str,
        key: str,
        job: str,
        *,
        requested_by: Literal["user", "agent"] = "user",
    ) -> dict:
        """登记本会话的单项取消请求，返回执行器最近确认的状态。

        Args:
            owner: 当前账号。
            key: 当前会话 ID。
            job: 要结束的任务 ID。
            requested_by: 发起操作的用户或 Agent，由调用入口指定。
        """
        # 首次请求和发起人一起落库，重复请求、执行器离线和重启都不会改变归属。
        changed = await self.pool.fetchval("""UPDATE moegal_jobs SET cancel_requested=true,
            snapshot=snapshot || jsonb_build_object('cancel_requested_by', $5::text)
            WHERE id=$1 AND owner=$2 AND session_id=$3 AND NOT discarded AND NOT cancel_requested
              AND state=ANY($4::text[]) RETURNING id""", job, owner, key, list(ACTIVE), requested_by)
        if changed:
            self.notify(key)
            await self.sync(job)
        return task_view(await self.scoped(owner, key, job))

    async def hide_from_list(self, owner: str, key: str, job: str) -> None:
        hidden = await self.pool.fetchval("""UPDATE moegal_jobs SET list_hidden=true
            WHERE id=$1 AND owner=$2 AND session_id=$3 AND NOT discarded AND state=ANY($4::text[])
            RETURNING id""", job, owner, key, list(TERMINAL))
        if not hidden:
            await self.scoped(owner, key, job)
            raise HTTPException(409, "只能从列表移除已结束的任务。")
        self.notify(key)

    async def logs(
        self,
        owner: str,
        key: str,
        job: str,
        after: int = 0,
        *,
        recent: bool = False,
    ) -> dict:
        row = await self.scoped(owner, key, job)
        if row["state"] == "submitting":
            return {"entries": [], "truncated": False}
        executor = self.executors.resolve(row["backend"], row["kind"], job_environment(row))
        if executor is None and not row["backend"].startswith("mcp."):
            raise HTTPException(503, "任务执行器不可用。")
        try:
            if executor is None:
                page = log_page(json.loads(row["snapshot"]).get("log_tail") or [], after)
            else:
                page = await executor.logs(
                    request_from_row(row), after=after, recent=recent, terminal=row["state"] in TERMINAL,
                )
            if not isinstance(page["entries"], list) or not isinstance(page["truncated"], bool):
                raise ValueError("无效的日志页。")
            for entry in page["entries"]:
                if not isinstance(entry["seq"], int) or not isinstance(entry["content"], str):
                    raise ValueError("无效的日志记录。")
            return page
        except Exception as exc:
            logger.warning("任务 %s 的执行器 %s 无法提供日志 (%s)", job, row["backend"], type(exc).__name__)
            raise HTTPException(503, "暂时无法读取任务日志。") from None

    async def poll(self) -> None:
        # 即使配置中最后一个 MCP 服务也被移除，仍需结束其尚未完成的任务。
        rows = await self.pool.fetch(
            """SELECT id FROM moegal_jobs WHERE (state IN ('submitting','queued','starting','running')
               OR cancel_requested) AND ($1 OR backend LIKE 'mcp.%') ORDER BY created""",
            self.executors.enabled,
        )
        await asyncio.gather(*(self.sync(row["id"]) for row in rows))
