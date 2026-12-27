import asyncio
import json
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Iterable
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from typing import Any, TypeVar
from uuid import UUID, uuid4
from weakref import WeakValueDictionary
from zoneinfo import ZoneInfo

import asyncpg
import httpx
from fastapi import HTTPException
from pydantic_ai import Agent, AgentRunResult, Conversation
from pydantic_ai.conversation_store import ConversationConflict, ConversationRecord
from pydantic_ai.exceptions import ModelNotFoundError, UnexpectedModelBehavior
from pydantic_ai.messages import (
    ModelRequest, OperatorSource, OperatorText, PartDeltaEvent, PartStartEvent,
    TextPart, TextPartDelta, ThinkingPart, ThinkingPartDelta, UserPromptPart,
)
from pydantic_ai_harness.detect_loops import LoopDetectedError

from filesystem_service.contracts import WorkspaceError
from ..environment import ExecutionEnvironment, job_environment
from ..harness.compaction import ContextWindowFull
from ..harness.images import ImageContext
from ..harness.run import ChatRun
from ..harness.policy import (
    CacheMonitors, ExecutionPaused, ExecutionReminder, model_quota_error, model_request_rejected, transient_model_error,
)
from ..harness.trajectory import RunTrace
from ..harness.tools import prepare_tools
from ..harness.web import DeepSeekWeb, WebCard
from ..jobs.queue import ACTIVE, TERMINAL, JobQueue, task_view
from ..jobs.registry import ExecutorRegistry
from ..jobs.windows import WindowsCommands
from ..mcp.config import MCPConfig
from ..models.catalog import ModelOption, UpstreamModel
from ..models.context import last_user_model, switched_from
from ..workspaces.store import Workspaces
from ..workspaces.client import WorkspaceFiles
from ..workspaces.uploads import Uploads, UploadScope
from .events import SessionChanges
from .jobs import RunJobs, wake_id
from .history import delivered_task_notices, first_title, session_detail, session_summary
from .schemas import (
    BackgroundTask, ChatRequest, ChatResponse, QueuedMessage, SessionDetail, SessionList, SessionSummary,
    StopReceipt, TaskNotice, ToolActivity, Turn, TurnInput,
)
from .store import ChatStore, SessionDeleted, UnknownSession
from .recovery import RecoveryStore
from .stops import StopContext, begin_stop, clear_waiting, finish_stop, is_stopping, write_stop
from .workspace import bound_workspace, select_workspace
from .trajectory import Trajectories

logger = logging.getLogger(__name__)
ReplyT = TypeVar("ReplyT")
ModelResolver = Callable[[], Awaitable[tuple[ModelOption, UpstreamModel | None]]]


class Sessions:
    """协调会话历史、模型轮次、后台任务与事件流。

    Args:
        store: 持久化会话与执行进度的存储。
        title_agent: 自动生成会话标题的 Agent，未启用聊天时为 None。
        workspaces: 项目工作区及文件服务。
        sandbox: 可选的沙箱协调器客户端。
        windows: 本机 PowerShell 执行器，当前主机不支持时为 None。
        default_model_id: 未显式选模型时使用的 ID，用于重复提交校验。
        trace_secrets: 轨迹采集时需要隐藏的密钥等敏感值。
        web: 可选的官方网页搜索和抓取客户端。
        mcp: 按所选环境启用的 MCP 服务。
    """

    def __init__(
        self,
        store: ChatStore,
        title_agent: Agent[None, str] | None,
        workspaces: Workspaces,
        sandbox: httpx.AsyncClient | None = None,
        *,
        windows: WindowsCommands | None = None,
        default_model_id: str,
        trace_secrets: Iterable[str] = (),
        web: DeepSeekWeb | None = None,
        mcp: MCPConfig | None = None,
    ) -> None:
        self.sandbox = sandbox
        self.windows = windows
        self.web = web
        self.mcp = mcp
        self.workspaces = workspaces
        self.uploads = Uploads(workspaces)
        self.store = store
        self._running: dict[str, Turn] = {}
        self.traces = Trajectories(workspaces.pool, trace_secrets)
        self.cache_monitors = CacheMonitors()
        self.jobs = JobQueue(
            workspaces.pool, ExecutorRegistry(lambda: self.sandbox), self._notify,
            self._notice_position, self._trace_terminal, workspaces=workspaces,
        )
        self._title_agent = title_agent
        self._default_model_id = default_model_id
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._edits: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._channels: WeakValueDictionary[str, SessionChanges] = WeakValueDictionary()
        self._live: dict[tuple[str, str], Turn] = {}
        self._workers: dict[asyncio.Task[Any], tuple[str, str, UUID | None]] = {}
        self._worker_turns: dict[asyncio.Task, Turn] = {}
        self._saving_replies: set[asyncio.Task] = set()
        self._compact_workers: dict[str, asyncio.Task] = {}
        self._active_shells = {}
        self._selecting: dict[tuple[str, str], int] = {}
        self.queue_changed = asyncio.Event()
        self.stop_changed = asyncio.Event()
        self._titles: dict[str, asyncio.Task[None]] = {}

    def windows_available(self) -> bool:
        return self.windows is not None

    async def _before_external_call(self, key: str) -> None:
        """先等待进行中的聊天中止操作完成，避免确认中止后才启动外部调用。"""
        async with self._edits.setdefault(key, asyncio.Lock()):
            pass

    async def workspace_for_session(
        self,
        owner: str,
        session: UUID,
        expected_environment: ExecutionEnvironment | None = None,
    ) -> WorkspaceFiles:
        """从已保存的会话绑定解析文件面板和上传接口共用的工作区。

        Args:
            owner: 当前登录账号。
            session: 请求访问的会话 ID。
            expected_environment: 页面显示的位置，只用于检测其他标签页切换偏好。
        """
        key = str(session)
        record = await self.store.owned_record(key, owner)
        if not record:
            raise WorkspaceError(404, "会话不存在。")
        if project := bound_workspace(record):
            files = await self.workspaces.open(owner, project)
        else:
            environment = await self.workspaces.environment(owner)
            files = self.workspaces.session_files(owner, key, environment)
        if expected_environment and files.execution_environment != expected_environment:
            raise WorkspaceError(409, "工作区位置已改变，请刷新文件面板。")
        return files

    def _commands_available(self, environment: ExecutionEnvironment) -> bool:
        return self.windows_available() if environment == "windows" else self.sandbox is not None

    def _trace_terminal(self, row: asyncpg.Record) -> None:
        trace = RunTrace(self.traces.emit, row["session_id"], row["turn_id"], purpose="后台任务")
        trace.note("job", row["description"], task_view(row), job=row["id"], job_state=row["state"])

    def _notice_position(self, key: str) -> dict:
        turn = self._running.get(key)
        if turn is None:
            # A newly accepted turn may still be waiting for its session lock.
            turn = next((t for (session, _), t in self._live.items() if session == key and t.status == "streaming"), None)
        if turn is None:
            return {}
        return {"turn_id": turn.id, "attempt": turn.attempt, "activity_index": len(turn.activity),
                "text_offset": len(turn.assistant)}

    def _lock_for(self, session_id: str) -> asyncio.Lock:
        return self._locks.setdefault(session_id, asyncio.Lock())

    def _start_reply(self, key: str, run: Coroutine[Any, Any, ReplyT], owner: str, workspace_id: UUID | None,
                     turn: Turn | None = None) -> asyncio.Task[ReplyT]:
        task = asyncio.create_task(run)
        self._workers[task] = (key, owner, workspace_id)
        if turn is not None:
            self._worker_turns[task] = turn
        def finished(worker):
            self._workers.pop(worker)
            self._worker_turns.pop(worker, None)
            self._saving_replies.discard(worker)
            self.queue_changed.set()
        task.add_done_callback(finished)
        return task

    async def delete(self, session_id: UUID, owner: str) -> None:
        key = str(session_id)
        async with self._edits.setdefault(key, asyncio.Lock()):
            await self.store.delete_session(key, owner)
            self.cache_monitors.discard(key)
            tasks = [task for task, (session_key, _, _) in self._workers.items() if session_key == key]
            if title := self._titles.pop(key, None):
                tasks.append(title)
            for task in tasks:
                task.cancel()
            for live_key in [item for item in self._live if item[0] == key]:
                del self._live[live_key]
            self._notify(key)
        # Cancelled generators finish under the edit lock, so join them after releasing it.
        await asyncio.gather(*tasks, return_exceptions=True)
        rows = await self.jobs.pool.fetch("SELECT id FROM moegal_jobs WHERE session_id=$1 AND owner=$2 AND discarded", key, owner)
        await asyncio.gather(*(self.jobs.sync(row["id"]) for row in rows))
        try:
            await self.workspaces.cleanup_session(owner, key)
        except WorkspaceError:
            logger.warning("会话工作区将在文件网关恢复后清理。")

    async def delete_workspace(self, workspace_id: UUID, owner: str) -> None:
        files = await self.workspaces.begin_removal(owner, workspace_id)
        if files is None:
            return
        environment = files.execution_environment
        keys = await self.store.workspace_session_ids(owner, workspace_id)
        if await self.jobs.pool.fetchval("""SELECT 1 FROM moegal_jobs WHERE owner=$1 AND project=$2
                AND state=ANY($3::text[]) LIMIT 1""", owner, str(workspace_id), list(ACTIVE)):
            await self.jobs.pool.execute("UPDATE moegal_jobs SET discarded=true,cancel_requested=true WHERE owner=$1 AND project=$2",
                                         owner, str(workspace_id))
            # 先阻止派发。每个会话随后按原执行器逐项清理，沙箱另有项目挂载要回收。
            if environment == "sandbox" and self.sandbox and await self.jobs.pool.fetchval(
                "SELECT 1 FROM moegal_jobs WHERE owner=$1 AND project=$2 AND backend='sandbox' LIMIT 1",
                owner, str(workspace_id),
            ):
                try:
                    response = await self.sandbox.delete(f"/projects/{owner}/{workspace_id}/sandboxes", timeout=20)
                    response.raise_for_status()
                except httpx.HTTPError:
                    logger.warning("Project task cancellation pending for %s", workspace_id)
        # A synchronous /chat request may still be generating its first, as-yet unsaved reply.
        keys.update(key for key, account, project in self._workers.values() if account == owner and project == workspace_id)
        for key in keys:
            await self.delete(UUID(key), owner)
        try:
            await self.workspaces.finish_removal(files)
        except WorkspaceError as exc:
            if environment != "sandbox" or exc.status != 409 or not self.sandbox:
                raise
            try:
                response = await self.sandbox.delete(f"/projects/{owner}/{workspace_id}/sandboxes", timeout=20)
                response.raise_for_status()
            except httpx.HTTPError:
                raise WorkspaceError(503, "项目正在等待沙箱回收。") from None
            await self.workspaces.finish_removal(files)

    def _notify(self, key: str, *, snapshot: bool = True) -> None:
        if channel := self._channels.get(key):
            channel.notify(snapshot=snapshot)

    async def list(self, owner: str) -> SessionList:
        titling = set(self._titles)
        live_sessions = {key for key, _ in self._live}
        records = await self.store.list_conversations(scope=owner)
        locations = await self.store.last_user_environments(records)
        summaries = []
        for record in records:
            item = session_summary(record, self._live, self._titles)
            item.last_execution_environment = locations[record.conversation_id]
            if not (record.metadata or {}).get("moegal_manual_title") and (
                record.conversation_id in titling or (record.head_id is None and record.conversation_id in live_sessions)
            ):
                item.title_pending = True
            summaries.append(item)
        return SessionList(sessions=sorted(summaries, key=lambda item: item.updated_at, reverse=True))

    async def rename(self, session_id: UUID, owner: str, title: str) -> SessionSummary:
        """保存手动标题，只锁定会话编辑，不阻塞正在生成的回复。

        Args:
            session_id: 要重命名的会话。
            owner: 已登录账号 ID。
            title: 已校验并去除首尾空白的单行标题。
        """
        key = str(session_id)
        async with self._edits.setdefault(key, asyncio.Lock()):
            record = await self.store.owned_record(key, owner)
            if record is None:
                raise UnknownSession
            updated = await self.store.update(
                key, scope=owner, title=title, metadata={**(record.metadata or {}), "moegal_manual_title": True},
            )
            if task := self._titles.pop(key, None):
                task.cancel()
            self._notify(key)
            summary = session_summary(updated, self._live, self._titles)
            summary.last_execution_environment = (await self.store.last_user_environments([updated]))[key]
            return summary

    async def _detail(self, record: ConversationRecord) -> SessionDetail:
        entries = await self.store.read_history(record.head_id)
        summary = session_summary(record, self._live, self._titles)
        detail = session_detail(record, entries, summary, self._live)
        messages = [*detail.turns, *detail.queued_messages]
        ids = {f.id for message in messages for f in message.attachments}
        if ids:
            rows = await self.uploads.pool.fetch("""SELECT id FROM moegal_uploads WHERE owner=$1 AND id=ANY($2::text[])
                AND state IN ('ready','publishing')""", record.scope, list(ids))
            available = {r["id"] for r in rows}
            for message in messages:
                message.attachments = [f.model_copy(update={"deleted": f.id not in available}) for f in message.attachments]
        turns = {turn.id: turn for turn in detail.turns}
        delivered = delivered_task_notices(entries, turns)
        for row in await self.jobs.rows(record.scope, record.conversation_id):
            task = BackgroundTask.model_validate(task_view(row))
            if row["notice"]:
                task.notice = TaskNotice.model_validate_json(row["notice"])
            placement = delivered.get(task.id)
            if placement and (not task.notice or (not task.notice.turn_id and placement.turn_id
                    and turns[placement.turn_id].created_at <= task.notice.at)):
                # Legacy events and non-streaming /chat runs have no live cursor.
                task.notice = placement.model_copy(update={"at": task.notice.at}) if task.notice else placement
            if origin := turns.get(row["turn_id"]):
                origin.tasks = [*origin.tasks, task]
            else:
                detail.unattached_tasks.append(task)
            wake = turns.get(wake_id(row["id"]))
            if row["state"] in ACTIVE or (not row["suppress_wake"] and row["delivered"] < 2 and row["wake_failed"] < 2
                    and not wake and (origin is None or origin.status != "failed")):
                detail.tasks_pending = True
        return detail

    async def detail(self, session_id: UUID, owner: str) -> SessionDetail | None:
        key = str(session_id)
        async with self._edits.setdefault(key, asyncio.Lock()):
            record = await self.store.owned_record(key, owner)
            return await self._detail(record) if record is not None else None

    async def reply(self, owner: str, body: ChatRequest, agent: Agent[None, str],
                    resolve_model: ModelResolver, catalog=None) -> ChatResponse | None:
        session_id = body.session_id or uuid4()
        key = str(session_id)
        if body.attachment_ids:
            # 两种聊天入口共用附件接纳事务，首次调用上游失败时也能找回原件。
            tid = str(uuid4())
            payload = TurnInput(**body.model_dump(exclude_unset=True, exclude={"session_id"}), create_session=body.session_id is None)
            channel = self._channels.setdefault(key, SessionChanges())
            await self.submit(owner, key, tid, payload, agent, resolve_model)
            revision = -1
            while True:
                changed = channel.changed
                if revision == channel.revision:
                    await changed.wait()
                    continue
                revision = channel.revision
                detail = await self.detail(session_id, owner)
                if not detail:
                    raise UnknownSession
                turn = next((t for t in detail.turns if t.id == tid), None)
                if turn and turn.status == "completed":
                    return ChatResponse(session_id=session_id, reply=turn.assistant)
                if turn and turn.status == "failed":
                    raise HTTPException(502, {"session_id": key, "detail": "回复失败，附件已保存在会话中。"})
                if not turn and not any(q.id == tid for q in detail.queued_messages):
                    raise HTTPException(409, "消息已取消。")
                await changed.wait()
        async with self._edits.setdefault(key, asyncio.Lock()):
            if body.session_id is not None:
                record = await self.store.owned_record(key, owner)
                if record is None:
                    raise UnknownSession
                if is_stopping(record):
                    raise HTTPException(409, "会话正在中止。")
                if operation := (record.metadata or {}).get("moegal_compact_pending"):
                    self._start_compaction(record, operation, agent, catalog)
            environment = await self.workspaces.environment(owner)
            pending = self._generate_reply(key, owner, body, agent, resolve_model, datetime.now(UTC), environment)
            worker = self._start_reply(key, pending, owner, body.workspace_id if body.session_id is None else None)
        try:
            output = await worker
        except asyncio.CancelledError as exc:
            if exc.args == ("user_stopped",):
                raise HTTPException(409, "用户已中止。") from None
            if await self.store.was_deleted(key, owner):
                raise SessionDeleted(key) from None
            raise
        return ChatResponse(session_id=session_id, reply=output) if output is not None else None

    async def _generate_reply(
        self,
        key: str,
        owner: str,
        body: ChatRequest,
        agent: Agent[None, str],
        resolve_model: ModelResolver,
        sent_at: datetime,
        environment: ExecutionEnvironment,
    ) -> str | None:
        async with self._lock_for(key):
            record = await self.store.owned_record(key, owner) if body.session_id else None
            files = await select_workspace(self.workspaces, owner, record, body.workspace_id,
                                           "workspace_id" in body.model_fields_set)
            if files:
                environment = files.execution_environment
            if body.session_id is None:
                conversation = Conversation(conversation_id=key)
            else:
                conversation = await self.store.load(key, scope=owner)
                if conversation is None:
                    return None

            first_answer = not conversation.messages
            existing_title = None
            if first_answer and body.session_id is not None:
                # A durable WebUI session can already contain a question awaiting its first successful reply.
                existing_title = record.title if record else None
            choice, model = await resolve_model()

            executions = []
            web_cards: list[WebCard] = []
            files = files or self.workspaces.session_files(owner, key, environment)
            project = str(files.project_id) if files.project_id else None
            jobs = None
            if await self.jobs.available(owner, key, project, environment):
                jobs = RunJobs(
                    self.jobs, owner, key, str(uuid4()), files, choice.id, body.message,
                    timezone=body.timezone.key, environment=environment,
                )
            before_external_call = partial(self._before_external_call, key)

            async def web_changed(card: WebCard) -> None:
                if card.status == "running":
                    await before_external_call()
                    web_cards.append(card)

            scope = self._upload_scope(owner, key, files, environment)
            images = ImageContext(self.uploads, scope, key, choice.supports_images)
            tools = prepare_tools(
                files=files, sandbox=self.sandbox, owner=owner, executions=executions, jobs=jobs,
                windows=self.windows, environment=environment, mcp=self.mcp,
                before_mcp_call=before_external_call,
                on_change=before_external_call, active_shells=self._active_shells, session_id=key,
                uploads=self.uploads, images=images, web=self.web, on_web_change=web_changed,
            )
            previous = switched_from(last_user_model(conversation.messages), choice)
            run = ChatRun(
                agent=agent,
                owner=owner,
                session_id=key,
                model=model,
                choice=choice,
                files=files,
                tools=tools,
                jobs=jobs,
                stop_context=self._stop_context(record, datetime.now(UTC)),
                switched_from=previous,
                compaction=await self.store.compaction(key, choice),
                local_time=sent_at.astimezone(body.timezone),
                images=images,
                environment=environment,
                commands_available=self._commands_available(environment),
                cache_monitor=self.cache_monitors.for_run(
                    key, choice.id, choice.name, project is not None,
                    self._commands_available(environment), jobs is not None, environment),
            )
            trace = run.compaction.trace = RunTrace(self.traces.emit, key, jobs.tid if jobs else str(uuid4()))
            with self.traces.first_turn(key, new=record is None):
                trace.note("user", "用户提问", body.message)
                saved = False
                try:
                    result = await run.reply(body.message, conversation)
                    result.response.metadata = {**(result.response.metadata or {}), "moegal_model": choice.model_dump(),
                                                "moegal_execution_environment": environment,
                                                "moegal_timezone": body.timezone.key, "moegal_prompted_at": sent_at.isoformat(),
                                                "moegal_executions": [card.model_dump() for card in executions],
                                                "moegal_web_cards": [card.model_dump() for card in web_cards]}
                    if project and record is None:
                        result.response.metadata["moegal_workspace_id"] = project
                    self._saving_replies.add(asyncio.current_task())
                    async with self._edits.setdefault(key, asyncio.Lock()):
                        await self.store.save_reply(result, run.compaction, base=conversation, scope=owner)
                    saved = True
                finally:
                    run.compaction.settle(saved)
                    if not saved and record is None and not project:
                        try:
                            await self.workspaces.discard_unbound_session(owner, key)
                        except (asyncpg.PostgresError, OSError, TimeoutError, WorkspaceError):
                            logger.warning("首次回复失败后，普通聊天工作区尚未完成清理。")
            if first_answer:
                self._start_title(key, body.message, result.output, expected_title=existing_title, tid=trace.turn)
            else:
                self._notify(key)
            return result.output

    def _busy(self, key: str) -> bool:
        return (self._lock_for(key).locked() or any(k == key for k, _ in self._live)
                or any(session == key and not task.done() for task, (session, _, _) in self._workers.items()))

    async def request_compaction(self, owner, key, operation_id, resolve_model, agent, catalog):
        edit = self._edits.setdefault(key, asyncio.Lock())
        async with edit:
            record = await self.store.owned_record(key, owner)
            if not record:
                raise UnknownSession
            metadata = record.metadata or {}
            if operation_id in metadata.get("moegal_compact_ids", []):
                return await self._detail(record)
            if metadata.get("moegal_compact_pending"):
                ids = [*metadata.get("moegal_compact_ids", []), operation_id]
                record = await self.store.update(key, metadata={**metadata, "moegal_compact_ids": ids})
                return await self._detail(record)
            epoch = metadata.get("moegal_stop")
        choice, _ = await resolve_model()
        async with edit:
            record = await self.store.owned_record(key, owner)
            if not record:
                raise UnknownSession
            metadata = dict(record.metadata or {})
            ids = metadata.get("moegal_compact_ids", [])
            if operation_id in ids:
                return await self._detail(record)
            if is_stopping(record) or metadata.get("moegal_stop") != epoch:
                raise HTTPException(409, "会话已中止或正在中止。")
            if not record.head_id and not self._busy(key):
                raise HTTPException(409, "暂无可以压缩的对话。")
            operation = metadata.get("moegal_compact_pending")
            if not operation:
                operation = {"id": operation_id, "model": choice.model_dump()}
                metadata.update(moegal_compact_pending=operation, moegal_compact_status="queued")
            metadata["moegal_compact_ids"] = [*ids, operation_id]
            record = await self.store.update(key, metadata=metadata)
            self._start_compaction(record, operation, agent, catalog)
            self._notify(key)
            return await self._detail(record)

    def _start_compaction(self, record, operation, agent, catalog):
        key = record.conversation_id
        if key in self._compact_workers and not self._compact_workers[key].done():
            return
        task = self._start_reply(key, self._manual_compaction(key, record.scope, operation, agent, catalog),
                                 record.scope, None)
        self._compact_workers[key] = task
        def finished(worker):
            if self._compact_workers.get(key) is worker:
                del self._compact_workers[key]
            if not worker.cancelled() and (error := worker.exception()):
                logger.warning("Compaction worker for %s failed (%s)", key, type(error).__name__)
        task.add_done_callback(finished)

    async def _manual_compaction(self, key, owner, operation, agent, catalog):
        edit = self._edits.setdefault(key, asyncio.Lock())
        async with self._lock_for(key):
            async with edit:
                record = await self.store.owned_record(key, owner)
                if not record or (record.metadata or {}).get("moegal_compact_pending") != operation:
                    return
                await self.store.update(key, metadata={**record.metadata, "moegal_compact_status": "running"})
                self._notify(key)
            choice = ModelOption.model_validate(operation["model"])
            context = await self.store.compaction(key, choice)
            context.trace = RunTrace(self.traces.emit, key, operation["id"], purpose="会话维护")
            try:
                model = catalog.model_override(choice) or agent.model
                transcript = [entry.message for entry in await self.store.read_history(record.head_id)]
                context.view = await context.reduce(context.project(transcript), model, "manual", transcript=transcript)
                status = "completed" if context.stats else "unchanged"
            except Exception as exc:
                status = "failed"
                logger.warning("Manual compaction for %s failed (%s)", key, type(exc).__name__)
            saved = False
            try:
                async with edit, self.jobs.pool.acquire() as db, db.transaction():
                    row = await db.fetchrow("""SELECT head_id,metadata FROM moegal_conv_records
                        WHERE conversation_id=$1 AND scope=$2 FOR UPDATE""", key, owner)
                    metadata = json.loads(row["metadata"]) if row else {}
                    if metadata.get("moegal_compact_pending") != operation or row["head_id"] != record.head_id:
                        return
                    del metadata["moegal_compact_pending"]
                    metadata["moegal_compact_status"] = status
                    await db.execute("UPDATE moegal_conv_records SET metadata=$2 WHERE conversation_id=$1", key, json.dumps(metadata))
                    if status == "completed":
                        await self.store.write_checkpoint(db, key, record.head_id, context)
                saved = status == "completed"
            finally:
                context.settle(saved)
            self._notify(key)

    def _stop_context(self, record, prompted_at):
        if record and (record.metadata or {}).get("moegal_stop"):
            return StopContext(self.jobs.pool, record.conversation_id, prompted_at)
        return None

    async def stop(self, owner: str, key: str, operation: str) -> StopReceipt:
        async with self._edits.setdefault(key, asyncio.Lock()):
            record = await self.store.owned_record(key, owner)
            if not record:
                raise UnknownSession
            previous = await self.jobs.pool.fetchrow("""SELECT id,outcome FROM moegal_chat_stops
                WHERE session_id=$1 AND (id=$2 OR $2=ANY(aliases))""", key, operation)
            if previous:
                return StopReceipt(**previous)
            selecting = [tid for session, tid in self._selecting if session == key]
            if is_stopping(record):
                # 另一个标签页也点了确认：合并到同一次清理，但仍清空此刻新排队的消息。
                active = StopReceipt.model_validate(record.metadata["moegal_stop"])
                metadata = dict(record.metadata)
                cleared = clear_waiting(metadata, selecting)
                async with self.jobs.pool.acquire() as db, db.transaction():
                    await db.execute("""UPDATE moegal_chat_stops SET aliases=array_append(aliases,$3),cleared=cleared OR $4
                        WHERE session_id=$1 AND id=$2""", key, active.id, operation, cleared)
                    if cleared:
                        await write_stop(db, key, metadata, active)
                self._notify(key)
                return active
            # 模型已经返回最终结果、只等保存的回复属于自然结束。让它完成落库。
            workers = [task for task, (session, _, _) in self._workers.items() if session == key
                       and not task.done() and task not in self._saving_replies
                       and (task not in self._worker_turns or self._worker_turns[task].status == "streaming")]
            turns = [self._worker_turns[task] for task in workers if task in self._worker_turns]
            shells = [shell.path for shell, session in self._active_shells.items() if session == key and shell.started]
            async with self.jobs.pool.acquire() as db, db.transaction():
                receipt = await begin_stop(db, record, operation, turns, bool(workers), shells, selecting)
            for turn in turns:
                turn.error = "user_stopped"
                self._live.pop((key, turn.id), None)
            for worker in workers:
                worker.cancel("user_stopped")
            self.stop_changed.set()
            self._notify(key)
            return receipt

    async def reconcile_stops(self):
        rows = await self.jobs.pool.fetch("SELECT * FROM moegal_chat_stops WHERE outcome='stopping'")
        for row in rows:
            key = row["session_id"]
            if any(session == key and not task.done() for task, (session, _, _) in self._workers.items()):
                continue
            try:
                if row["shells"] and self.sandbox is None:
                    continue
                for path in row["shells"]:
                    (await self.sandbox.delete(path, timeout=15)).raise_for_status()
                async with self._edits.setdefault(key, asyncio.Lock()):
                    record = await self.store.owned_record(key, row["owner"])
                    if is_stopping(record) and record.metadata["moegal_stop"]["id"] == row["id"]:
                        async with self.jobs.pool.acquire() as db, db.transaction():
                            finished = await finish_stop(db, record, row)
                        if finished:
                            self.queue_changed.set()
                            self._notify(key)
            except httpx.HTTPError:
                continue  # 保留“正在中止”，下次使用相同的沙箱轮次 ID 重试关闭。
        return bool(rows)

    async def cancel_message(self, owner: str, key: str, tid: str) -> None:
        async with self._edits.setdefault(key, asyncio.Lock()):
            record = await self.store.owned_record(key, owner)
            if not record:
                raise UnknownSession
            metadata = dict(record.metadata or {})
            cancelled = metadata.get("moegal_cancelled_messages", [])
            if tid in cancelled:
                return
            queue = metadata.get("moegal_queue", [])
            if not any(item["id"] == tid for item in queue):
                raise ConversationConflict(key)
            remaining = [item for item in queue if item["id"] != tid]
            if remaining:
                metadata["moegal_queue"] = remaining
            else:
                del metadata["moegal_queue"]
            metadata["moegal_cancelled_messages"] = [*cancelled, tid]
            await self.store.update(key, metadata=metadata)
            self._notify(key)

    async def submit(self, owner: str, key: str, tid: str, body: TurnInput, agent: Agent[None, str],
                     resolve_model: ModelResolver, *, wake_job: str | None = None, stage: int = 2) -> SessionDetail | None:
        sent_at = datetime.now(UTC)
        # 在等待模型解析或排队前固定选择，避免用户切换环境后将同一轮命令发到另一台机器。
        environment = await self.workspaces.environment(owner)
        edit = self._edits.setdefault(key, asyncio.Lock())
        selection = None
        admission = (key, tid)
        while True:
            async with edit:
                record = await self.store.owned_record(key, owner)
                if record is None:
                    if await self.store.was_deleted(key, owner):
                        raise SessionDeleted(key)
                    if not body.create_session:
                        return None
                metadata = (record.metadata or {}) if record else {}
                epoch = (metadata.get("moegal_stop") or {}).get("id")
                queue = metadata.get("moegal_queue", [])
                upload_ids = [str(item) for item in body.attachment_ids]
                if tid in metadata.get("moegal_cancelled_messages", []):
                    raise HTTPException(409, {"code": "message_cancelled", "message": "这条消息已取消。"})
                if queued := next((item for item in queue if item["id"] == tid), None):
                    if (body.attempt != 1 or queued["user"] != body.message
                            or [f["id"] for f in queued.get("attachments", [])] != upload_ids
                            or queued["model"]["id"] != (body.model or self._default_model_id)
                            or queued["model"].get("reasoning_effort") != body.reasoning_effort):
                        raise ConversationConflict(key)
                    return await self._detail(record)
                if wake_job:
                    job = await self.jobs.scoped(owner, key, wake_job)
                    environment = job_environment(job)
                    self.workspaces.check_environment(environment)
                    if (job["suppress_wake"] or job["delivered"] >= stage or job["wake_failed"] >= stage or queue
                            or metadata.get("moegal_compact_pending") or self._busy(key) or is_stopping(record)):
                        return None
                files = await select_workspace(self.workspaces, owner, record, body.workspace_id,
                                               "workspace_id" in body.model_fields_set)
                if files:
                    if wake_job and files.execution_environment != environment:
                        # 升级前的任务可能曾在另一端执行。保留回执，不在新位置自动续答。
                        await self.jobs.pool.execute("UPDATE moegal_jobs SET suppress_wake=true WHERE id=$1", wake_job)
                        return None
                    # 项目创建后固定位置；修改默认值只影响普通聊天和后续新建的项目。
                    environment = files.execution_environment
                detail = await self._detail(record) if record else None
                existing = next((t for t in detail.turns if t.id == tid), None) if detail else None
                if existing and upload_ids != [f.id for f in existing.attachments]:
                    raise ConversationConflict(key)
                if existing and body.attempt == existing.attempt:
                    if (existing.user == body.message and existing.model.id == (body.model or self._default_model_id)
                            and existing.model.reasoning_effort == body.reasoning_effort):
                        return detail
                    raise ConversationConflict(key)
                if selection is not None and not wake_job and epoch != before_lookup and not existing:
                    cancelled = metadata.get("moegal_cancelled_messages", [])
                    await self.store.update(key, metadata={**metadata, "moegal_cancelled_messages": [*cancelled, tid]})
                    raise HTTPException(409, {"code": "message_cancelled", "message": "这条消息已取消。"})
                if existing:
                    if existing.status != "failed" or body.attempt != existing.attempt + 1:
                        raise ConversationConflict(key)
                    if files and existing.execution_environment != environment:
                        raise WorkspaceError(409, "历史轮次的执行位置与当前项目不同，请重新提问。")
                elif body.attempt != 1 or (record and body.create_session):
                    raise ConversationConflict(key)

                if selection is not None:
                    choice, model = selection
                    if not wake_job and record and (queue or metadata.get("moegal_compact_pending") or self._busy(key) or is_stopping(record)):
                        if existing:
                            raise ConversationConflict(key)
                        item = QueuedMessage(
                            id=tid, user=body.message, model=choice, timezone=body.timezone.key,
                            sent_at=sent_at, execution_environment=environment,
                        )
                        scope = self._upload_scope(owner, key, files, environment)
                        async with self.uploads.admission(scope, upload_ids, self.store, supports_images=choice.supports_images) as (refs, store):
                            item.attachments = refs
                            await store.update(key, metadata={**metadata, "moegal_queue": [*queue, item.model_dump(mode="json")]})
                        detail.queued_messages.append(item)
                        self.queue_changed.set()
                        self._notify(key)
                        return detail
                    turn = Turn(id=tid, user=body.message, assistant="", model=choice, status="streaming",
                                execution_environment=existing.execution_environment if existing else environment,
                                task_update=bool(wake_job) or bool(existing and existing.task_update),
                                timezone=existing.timezone if existing else body.timezone.key,
                                sent_at=existing.sent_at if existing else sent_at, attempt=body.attempt,
                                created_at=existing.created_at if existing else datetime.now(UTC),
                                web_cards=list(existing.web_cards) if existing else [],
                                executions=existing.executions if existing else [], activity=list(existing.activity) if existing else [])
                    run = await self._make_run(agent, owner, key, model, files, turn, record)
                    if existing:
                        if not choice.supports_images and any(f.media_type and not f.deleted for f in existing.attachments):
                            raise WorkspaceError(422, "当前模型不支持图片输入，请切换到视觉模型。")
                        turn.attachments = existing.attachments
                    return await self._start_turn(run, record, detail, turn, [] if existing else upload_ids)
                # 模型查询可能等待上游；在锁外查询期间，用户仍可中止尚未入队的提问。
                before_lookup = epoch
                track = not wake_job and not existing
                if track:
                    self._selecting[admission] = self._selecting.get(admission, 0) + 1
            try:
                selection = await resolve_model()
            finally:
                if track:
                    self._selecting[admission] -= 1
                    if not self._selecting[admission]:
                        del self._selecting[admission]

    @staticmethod
    def _upload_scope(
        owner: str,
        key: str,
        files: WorkspaceFiles | None,
        environment: ExecutionEnvironment,
    ) -> UploadScope:
        if files:
            return UploadScope(owner, files.kind, str(files.workspace_id), files.execution_environment)
        return UploadScope(owner, "session", key, environment)

    async def _make_run(
        self,
        agent: Agent[None, str],
        owner: str,
        key: str,
        model: UpstreamModel | None,
        files: WorkspaceFiles | None,
        turn: Turn,
        record: ConversationRecord | None,
    ) -> ChatRun:
        tid = turn.id

        async def persist_activity() -> None:
            self._notify(key)
            async with self._edits.setdefault(key, asyncio.Lock()):
                current = await self.store.owned_record(key, owner)
                metadata = dict(current.metadata or {}) if current else {}
                pending = metadata.get("moegal_turns", {})
                if tid in pending and pending[tid]["attempt"] == turn.attempt:
                    pending[tid] = turn.model_dump(mode="json")
                    await self.store.update(key, metadata=metadata)

        async def task_registered(job_id: str) -> None:
            if not any(item.id == job_id for item in turn.activity):
                turn.activity.append(ToolActivity(kind="task", id=job_id, preamble=turn.assistant))
                turn.assistant = ""
                await persist_activity()

        async def changed() -> None:
            card = turn.executions[-1]
            if card.status == "running" and card.preamble is None:
                card.preamble, turn.assistant = turn.assistant, ""
                turn.activity.append(ToolActivity(kind="command", id=card.id, preamble=card.preamble))
            await persist_activity()

        async def web_changed(card: WebCard) -> None:
            # 按开始时间插入，异步完成时原地更新，保留穿插的回复和其他工具位置。
            if card.status == "running":
                turn.web_cards.append(card)
                turn.activity.append(ToolActivity(kind="web", id=card.id, preamble=turn.assistant))
                turn.assistant = ""
            await persist_activity()

        environment = turn.execution_environment
        self.workspaces.check_environment(environment)
        files = files or self.workspaces.session_files(owner, key, environment)
        project = str(files.project_id) if files.project_id else None
        jobs = None
        if await self.jobs.available(owner, key, project, environment):
            jobs = RunJobs(
                self.jobs, owner, key, tid, files, turn.model.id, turn.user, task_registered,
                timezone=turn.timezone, environment=environment,
            )
        scope = self._upload_scope(owner, key, files, environment)
        images = ImageContext(self.uploads, scope, key, turn.model.supports_images, tid)
        tools = prepare_tools(
            files=files, sandbox=self.sandbox, owner=owner, executions=turn.executions, on_change=changed,
            windows=self.windows, environment=environment, mcp=self.mcp,
            before_mcp_call=partial(self._before_external_call, key),
            jobs=jobs, active_shells=self._active_shells, session_id=key, uploads=self.uploads,
            resuming=turn.attempt > 1, images=images, web=self.web, on_web_change=web_changed,
        )
        # 用原提问时间区分“重试新消息”和“重新生成中止之前的回复”。
        context = None if turn.task_update else self._stop_context(record, turn.created_at)
        turn.resumable = True
        return ChatRun(
            agent, owner, key, model, turn.model, files, tools, jobs, context,
            local_time=(turn.sent_at or turn.created_at).astimezone(ZoneInfo(turn.timezone)),
            recovery=RecoveryStore(self.workspaces.pool, key, tid, turn.attempt),
            environment=environment, commands_available=self._commands_available(environment),
            images=images,
        )

    async def _start_turn(self, run: ChatRun, record: ConversationRecord | None, detail: SessionDetail | None,
                          turn: Turn, upload_ids=()) -> SessionDetail:
        key = run.session_id
        metadata = dict(record.metadata or {}) if record else {}
        last_reply_model = detail.last_reply_model if detail else None
        if not turn.task_update:
            turn.switched_from = switched_from(last_reply_model, turn.model)
        if detail and detail.queued_messages and detail.queued_messages[0].id == turn.id:
            # Persist admission and its removal from the queue together.
            detail.queued_messages.pop(0)
            if detail.queued_messages:
                metadata["moegal_queue"] = [item.model_dump(mode="json") for item in detail.queued_messages]
            else:
                del metadata["moegal_queue"]
        scope = self._upload_scope(run.owner, key, run.files, run.environment)
        async with self.uploads.admission(scope, upload_ids, self.store, new_session=record is None,
                                          supports_images=run.choice.supports_images) as (refs, store):
            turn.attachments = refs or turn.attachments
            run = replace(run, attachments=tuple(turn.attachments))
            metadata.setdefault("moegal_turns", {})[turn.id] = turn.model_dump(mode="json")
            metadata["moegal_sent_at"] = datetime.now(UTC).isoformat()
            if record is None:
                if run.files and run.files.project_id:
                    metadata["workspace_id"] = str(run.files.project_id)
                title = first_title(turn.user or turn.attachments[0].name)
                record = ConversationRecord(conversation_id=key, scope=run.owner, head_id=None, title=title, metadata=metadata)
                await store.write_record(record, expected_revision=None)
            else:
                record = await store.update(key, metadata=metadata)
        if turn.status == "failed":
            # 已移除供应商的待发提问仍要保存，不能阻塞队列或改用其他供应商。
            self.queue_changed.set()
            self._notify(key)
            return await self._detail(record)
        self._live[key, turn.id] = turn
        self._start_reply(
            key, self._stream_reply(run, turn, record.title), run.owner,
            run.files.project_id if run.files else None, turn,
        )
        self._notify(key)
        turns = [t for t in detail.turns if t.id != turn.id] if detail else []
        previous = next((t for t in detail.turns if t.id == turn.id), None) if detail else None
        view = turn.model_copy(update={"tasks": previous.tasks}) if previous else turn.model_copy()
        return SessionDetail(**session_summary(record, self._live, self._titles).model_dump(),
                             context_usage=detail.context_usage if detail else None,
                             last_compaction=metadata.get("moegal_last_compaction"),
                             compaction_status=metadata.get("moegal_compact_status"),
                             last_reply_model=last_reply_model, last_stop=metadata.get("moegal_stop"),
                             queued_messages=detail.queued_messages if detail else [],
                             tasks_pending=bool(detail and detail.tasks_pending),
                             unattached_tasks=detail.unattached_tasks if detail else [],
                             turns=sorted([*turns, view], key=lambda t: t.created_at))

    async def _generate_turn(
        self, run: ChatRun, turn: Turn, conversation: Conversation,
    ) -> AgentRunResult[str]:
        """从已确认的边界续行；只有上游模型错误可以自动重试。

        Args:
            run: 当前轮次的工具和运行策略。
            turn: 网页可见的轮次。
            conversation: 已正式提交的会话历史。
        """
        base = conversation
        prompt = turn.user
        if turn.attempt > 1:
            suffix = await run.recovery.restore()
            if suffix:
                # 旧轮次暂停期间可能已有新的问答；仅追加未提交的原始轮次。
                reminder = ExecutionReminder(
                    content=OperatorText("继续原来的工作，保留已有结果。命令进程或临时沙箱可能已结束，先核对工作目录，不要重复结果不明的操作。"),
                    source=OperatorSource(), scope="conversation")
                if isinstance(suffix[-1], ModelRequest):
                    parts = [*suffix[-1].parts, reminder]
                    if run.switched_from:
                        notice = f"模型已从 {run.switched_from.name} 切换到 {run.choice.name}。"
                        if not any(isinstance(p, UserPromptPart) and p.content == notice for m in suffix
                                   if isinstance(m, ModelRequest) for p in m.parts):
                            parts.append(UserPromptPart(notice))
                    suffix[-1] = replace(suffix[-1], parts=parts)
                conversation = replace(base, messages=[*base.messages, *suffix])
                prompt = None
                if run.jobs:
                    await run.jobs.restore(suffix)
            elif turn.executions:
                return await run.answer_from_commands(turn.user, conversation, turn.id, turn.executions, [])

        boundary = (turn.assistant, turn.thinking, turn.thinking_started_at)

        def remember_boundary() -> None:
            nonlocal boundary
            boundary = (turn.assistant, turn.thinking, turn.thinking_started_at)

        run.policy.on_boundary = remember_boundary
        empty_retries = 0
        # 同一个前台沙箱跨模型重试保留，避免丢掉依赖和临时文件。
        async with run.tools as toolsets:
            while True:
                try:
                    async with run.stream(prompt, conversation, turn.id, toolsets=toolsets) as events:
                        async for event in events:
                            match event:
                                case PartStartEvent(part=TextPart(content=text)) | PartDeltaEvent(delta=TextPartDelta(content_delta=text)):
                                    turn.assistant += text
                                    self._notify(run.session_id, snapshot=False)
                                case (PartStartEvent(part=ThinkingPart(content=text))
                                      | PartDeltaEvent(delta=ThinkingPartDelta(content_delta=text))) if text is not None:
                                    first_thought = turn.thinking_started_at is None
                                    if first_thought:
                                        turn.thinking_started_at = datetime.now(UTC)
                                    elif isinstance(event, PartStartEvent):
                                        turn.thinking += "\n\n"
                                    turn.thinking += text
                                    self._notify(run.session_id, snapshot=first_thought)
                        result = events.result
                    if result is None or result.response.state != "complete" or not result.output.strip():
                        empty_retries += 1
                        run.policy.failed_model_step = True
                        raise UnexpectedModelBehavior("Incomplete model response")
                    return result
                except Exception as exc:
                    if not transient_model_error(exc) or not (run.policy.model_in_flight or run.policy.failed_model_step):
                        raise
                    if empty_retries > 2 or not await run.policy.retry():
                        raise
                    suffix = await run.recovery.restore()
                    if not suffix:
                        raise
                    turn.assistant, turn.thinking, turn.thinking_started_at = boundary
                    self._notify(run.session_id)
                    conversation = replace(base, messages=[*base.messages, *suffix])
                    prompt = None
                    if run.jobs:
                        await run.jobs.restore(suffix)

    async def _stream_reply(self, run: ChatRun, turn: Turn, expected_title: str | None) -> None:
        key = run.session_id
        try:
            async with self._lock_for(key):
                conversation = await self.store.load(key, scope=run.owner)
                assert conversation is not None
                run = replace(
                    run, compaction=await self.store.compaction(key, run.choice),
                    cache_monitor=self.cache_monitors.for_run(
                        key, run.choice.id, run.choice.name, bool(run.files and run.files.project_id),
                        run.commands_available, run.jobs is not None, run.environment),
                )
                trace = run.compaction.trace = RunTrace(self.traces.emit, key, turn.id, turn.attempt,
                                                        "后台任务唤醒" if turn.task_update else "回复")
                trace.note("user", "后台任务唤醒" if turn.task_update else "用户提问", turn.user)
                first = not conversation.messages
                if not turn.task_update:
                    # A synchronous reply can commit between admission and acquisition of the generation lock.
                    previous = switched_from(last_user_model(conversation.messages), turn.model)
                    if turn.switched_from != previous:
                        turn.switched_from = previous
                        self._notify(key)
                    if previous:
                        run = replace(run, switched_from=previous)
                self._running[key] = turn
                try:
                    for attachment in turn.attachments:
                        if not attachment.deleted:
                            await self.uploads.sync(attachment.id)
                    result = await self._generate_turn(run, turn, conversation)
                finally:
                    del self._running[key]
                if result.response.state != "complete" or not result.output.strip():
                    raise UnexpectedModelBehavior("Incomplete model response")
                result.response.metadata = {
                    **(result.response.metadata or {}), "moegal_model": turn.model.model_dump(),
                    "moegal_execution_environment": turn.execution_environment,
                    "moegal_executions": [card.model_dump() for card in turn.executions],
                    "moegal_web_cards": [card.model_dump() for card in turn.web_cards],
                    "moegal_uploads": [f.model_dump() for f in turn.attachments],
                    "moegal_turn_id": turn.id, "moegal_attempt": turn.attempt, "moegal_sent_at": turn.created_at.isoformat(),
                    "moegal_timezone": turn.timezone, "moegal_prompted_at": (turn.sent_at or turn.created_at).isoformat(),
                    "moegal_task_update": turn.task_update, "moegal_activity": [item.model_dump() for item in turn.activity],
                    "moegal_waiting_for_tasks": bool(run.jobs and run.jobs.yielding),
                    "moegal_waiting_task_ids": sorted(run.jobs.waiting) if run.jobs else [],
                }
                # Text before calls such as list_tasks has no tool card to hold it.
                # Keep that text so live notice offsets still refer to the same reply after reload.
                if turn.assistant.endswith(result.output) and len(turn.assistant) > len(result.output):
                    result.response.metadata["moegal_reply_prefix"] = turn.assistant[:-len(result.output)]
                self._saving_replies.add(asyncio.current_task())
                async with self._edits.setdefault(key, asyncio.Lock()):
                    await self.store.save_reply(result, run.compaction, base=conversation)
                    run.compaction.settle(True)
                    turn.assistant = result.response.metadata.get("moegal_reply_prefix", "") + result.output
                    turn.status = "completed"
                    turn.resumable = False
                    turn.waiting_for_tasks = bool(run.jobs and run.jobs.yielding)
                    turn.waiting_task_ids = sorted(run.jobs.waiting) if run.jobs else []
                if first and not turn.task_update:
                    self._start_title(key, turn.user, result.output, expected_title=expected_title, tid=turn.id)
        except asyncio.CancelledError:
            turn.error = turn.error or "interrupted"
            raise
        except ContextWindowFull:
            turn.error = "context_window_full"
        except LoopDetectedError:
            turn.error = "loop_detected"
        except ExecutionPaused:
            turn.error = "execution_paused"
        except Exception as exc:
            turn.error = turn.error or (
                "model_unavailable" if isinstance(exc, ModelNotFoundError) else
                "upstream_quota_exceeded" if model_quota_error(exc) else
                "model_request_rejected" if model_request_rejected(exc) else
                "upstream_retry_exhausted" if transient_model_error(exc) and (
                    run.policy.failed_model_step or run.policy.model_in_flight) else "generation_failed"
            )
            logger.warning("Reply generation for %s failed (%s)", key, type(exc).__name__)
        finally:
            if run.compaction:
                run.compaction.settle(False)
            if turn.status != "completed":
                turn.status = "failed"
                turn.error = turn.error or "interrupted"
                turn.interrupt_tools()
            try:
                await self._finish_turn(key, turn)
            except Exception as exc:
                logger.warning("Saving turn state for %s failed (%s)", key, type(exc).__name__)
            finally:
                if self._live.get((key, turn.id)) is turn:
                    del self._live[key, turn.id]
                self._notify(key)

    async def _finish_turn(self, key: str, turn: Turn) -> None:
        async with self._edits.setdefault(key, asyncio.Lock()):
            record = await self.store.read_record(key)
            if record is None:
                return
            metadata = dict(record.metadata or {})
            pending = metadata.get("moegal_turns", {})
            if pending.get(turn.id, {}).get("attempt") != turn.attempt:
                return
            if turn.status == "completed":
                pending.pop(turn.id)
            else:
                pending[turn.id] = turn.model_dump(mode="json")
            await self.store.update(key, metadata=metadata)

    def events(self, session_id: UUID, owner: str) -> AsyncGenerator[str, None]:
        key = str(session_id)
        channel = self._channels.setdefault(key, SessionChanges())
        return channel.stream(key, lambda: self.detail(session_id, owner), self._live)

    def _start_title(self, session_id: str, question: str, answer: str, *, expected_title: str | None = None, tid=None) -> None:
        self._titles[session_id] = asyncio.create_task(
            self._generate_title(session_id, question, answer, expected_title or first_title(question), tid))
        self._notify(session_id)

    async def _generate_title(self, session_id: str, question: str, answer: str, expected_title: str, tid=None) -> None:
        try:
            # 首轮生成期间也允许改名，重试首轮时临时标题可能已是用户指定的标题。
            record = await self.store.read_record(session_id)
            if record is None or (record.metadata or {}).get("moegal_manual_title"):
                return
            prompt = json.dumps({"提问": question[:1600], "回复": answer[:2000]}, ensure_ascii=False)
            assert self._title_agent is not None
            async with asyncio.timeout(30):
                result = await self._title_agent.run(prompt, capabilities=[RunTrace(self.traces.emit, session_id, tid, purpose="自动命名")])
            title = " ".join(result.output.split()).strip('“”"').strip()[:40]
            if title:
                async with self._edits.setdefault(session_id, asyncio.Lock()):
                    record = await self.store.read_record(session_id)
                    if record is None or (record.metadata or {}).get("moegal_manual_title"):
                        return
                    write = asyncio.create_task(self.store.update(session_id, title=title, expected_title=expected_title))
                    try:
                        await asyncio.shield(write)
                    except asyncio.CancelledError:
                        await write
                        raise
        except Exception as exc:
            logger.warning("Title generation for %s failed (%s)", session_id, type(exc).__name__)
        finally:
            self._titles.pop(session_id, None)
            self._notify(session_id)

    async def dispatch_messages(self, agent, catalog):
        if not agent or not catalog:
            return
        for row in await self.store.queued_sessions():
            key, owner = row["conversation_id"], row["scope"]
            try:
                async with self._edits.setdefault(key, asyncio.Lock()):
                    if self._busy(key):
                        continue
                    record = await self.store.owned_record(key, owner)
                    if not record or is_stopping(record):
                        continue
                    if operation := (record.metadata or {}).get("moegal_compact_pending"):
                        self._start_compaction(record, operation, agent, catalog)
                        continue
                    if not (record.metadata or {}).get("moegal_queue"):
                        continue
                    detail = await self._detail(record)
                    message = detail.queued_messages[0]
                    files = await select_workspace(self.workspaces, owner, record, None, False)
                    turn = Turn(id=message.id, user=message.user, assistant="", model=message.model, attachments=message.attachments,
                                execution_environment=message.execution_environment,
                                status="streaming", timezone=message.timezone, sent_at=message.sent_at, created_at=datetime.now(UTC))
                    try:
                        model = catalog.model_override(message.model)
                    except ModelNotFoundError:
                        model = None
                        turn.status, turn.error = "failed", "model_unavailable"
                    if files and files.execution_environment != turn.execution_environment:
                        # 升级前按账号偏好排队的本机消息不能在旧云端项目中重放。
                        turn.status, turn.error = "failed", "execution_paused"
                    run = await self._make_run(agent, owner, key, model, files, turn, record)
                    if turn.status == "failed":
                        turn.resumable = False
                    await self._start_turn(run, record, detail, turn)
            except Exception:
                logger.exception("Could not dispatch queued message for %s", key)

    async def poll_jobs(self, agent, catalog):
        await self.jobs.poll()
        if not agent or not catalog:
            return
        rows = await self.jobs.pool.fetch("""SELECT * FROM moegal_jobs WHERE NOT discarded AND NOT suppress_wake AND
            ((delivered<2 AND wake_failed<2 AND state = ANY($1::text[])) OR
             (delivered=0 AND wake_failed=0 AND NOT cancel_requested AND (confirm_later OR snapshot->>'queued'='true')
              AND snapshot->>'admitted' IS NOT NULL))
            ORDER BY created""",
                                          list(TERMINAL))
        for row in rows:
            key, owner, model_id = row["session_id"], row["owner"], row["model"]
            if self._lock_for(key).locked() or any(k == key for k, _ in self._live):
                continue
            try:
                detail = await self.detail(UUID(key), owner)
                if detail is None:
                    # A synchronous first turn may have submitted a job before its reply was committed.
                    origin = Turn(id=row["turn_id"], user=row["prompt"], assistant="", status="failed", error="interrupted",
                                  execution_environment=job_environment(row),
                                  model=ModelOption(id=model_id, name=model_id), created_at=row["created"])
                    metadata = {"moegal_turns": {origin.id: origin.model_dump(mode="json")}}
                    if row["project"]:
                        metadata["workspace_id"] = row["project"]
                    await self.store.write_record(ConversationRecord(conversation_id=key, scope=owner, head_id=None,
                                                  title=first_title(origin.user), metadata=metadata), expected_revision=None)
                stage = 2 if row["state"] in TERMINAL else 1
                tid = wake_id(row["id"], stage)
                existing = next((t for t in detail.turns if t.id == tid), None) if detail else None
                if existing:
                    if existing.status == "failed":
                        await self.jobs.pool.execute("UPDATE moegal_jobs SET wake_failed=GREATEST(wake_failed,$1) WHERE id=$2",
                                                     stage, row["id"])
                    continue
                origin_turn = next((t for t in detail.turns if t.id == row["turn_id"]), None) if detail else None
                if origin_turn and origin_turn.status == "failed":
                    continue
                choice = (origin_turn.model if origin_turn and origin_turn.model.id == model_id
                          else ModelOption(id=model_id, name=model_id))
                try:
                    model = catalog.model_override(choice)
                except ModelNotFoundError:
                    # 原任务结果仍在，只停止无法路由的自动续答，不跨供应商 fallback。
                    await self.jobs.pool.execute("UPDATE moegal_jobs SET wake_failed=GREATEST(wake_failed,$1) WHERE id=$2",
                                                 stage, row["id"])
                    continue
                async def resolve():
                    return choice, model
                prompt = "根据后台任务结果继续处理原来的请求。" if stage == 2 else "简短告知用户已从队列提交的任务。"
                body = TurnInput(message=prompt, model=model_id, reasoning_effort=choice.reasoning_effort,
                                 timezone=origin_turn.timezone if origin_turn else "UTC",
                                 attempt=existing.attempt + 1 if existing else 1)
                await self.submit(owner, key, tid, body, agent, resolve, wake_job=row["id"], stage=stage)
            except (UnknownSession, SessionDeleted, ConversationConflict):
                continue
            except Exception:
                logger.exception("Could not resume background job %s", row["id"])

    async def close(self) -> None:
        workers = list(self._workers)
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        tasks = list(self._titles.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.traces.flush()
