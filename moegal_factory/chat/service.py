import asyncio
import json
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine
from datetime import UTC, datetime
from typing import Any, TypeVar
from uuid import UUID, uuid4
from weakref import WeakValueDictionary

import httpx
from pydantic_ai import Agent, Conversation, capture_run_messages
from pydantic_ai.conversation_store import ConversationConflict, ConversationRecord
from pydantic_ai.exceptions import ModelConnectionError, ModelNotFoundError, ModelRequestTimeout, UnexpectedModelBehavior
from pydantic_ai.messages import PartDeltaEvent, PartStartEvent, TextPart, TextPartDelta, ThinkingPart, ThinkingPartDelta
from pydantic_ai.models.openai import OpenAIChatModel

from filesystem_service.contracts import WorkspaceError
from ..harness.run import ChatRun
from ..harness.tools import prepare_tools
from ..models.catalog import DEFAULT_MODEL, ModelOption
from ..workspaces.store import Workspaces
from .events import SessionChanges
from .history import first_title, session_detail, session_summary
from .schemas import ChatRequest, ChatResponse, SessionDetail, SessionList, Turn, TurnInput
from .store import ChatStore, SessionDeleted, UnknownSession
from .workspace import select_workspace

logger = logging.getLogger(__name__)
ReplyT = TypeVar("ReplyT")
ModelResolver = Callable[[], Awaitable[tuple[ModelOption, OpenAIChatModel | None]]]


class Sessions:
    def __init__(self, store: ChatStore, title_agent: Agent[None, str] | None, workspaces: Workspaces, sandbox=None):
        self.sandbox = sandbox
        self.workspaces = workspaces
        self.store = store
        self._title_agent = title_agent
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._edits: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._channels: WeakValueDictionary[str, SessionChanges] = WeakValueDictionary()
        self._live: dict[tuple[str, str], Turn] = {}
        self._workers: dict[asyncio.Task[Any], tuple[str, str, UUID | None]] = {}
        self._titles: dict[str, asyncio.Task[None]] = {}

    def _lock_for(self, session_id: str) -> asyncio.Lock:
        return self._locks.setdefault(session_id, asyncio.Lock())

    def _start_reply(self, key: str, run: Coroutine[Any, Any, ReplyT], owner: str, workspace_id: UUID | None) -> asyncio.Task[ReplyT]:
        task = asyncio.create_task(run)
        self._workers[task] = (key, owner, workspace_id)
        task.add_done_callback(self._workers.pop)
        return task

    async def delete(self, session_id: UUID, owner: str) -> None:
        key = str(session_id)
        async with self._edits.setdefault(key, asyncio.Lock()):
            await self.store.delete_session(key, owner)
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

    async def delete_workspace(self, workspace_id: UUID, owner: str) -> None:
        if not await self.workspaces.begin_removal(owner, workspace_id):
            return
        keys = await self.store.workspace_session_ids(owner, workspace_id)
        # A synchronous /chat request may still be generating its first, as-yet unsaved reply.
        keys.update(key for key, account, project in self._workers.values() if account == owner and project == workspace_id)
        for key in keys:
            await self.delete(UUID(key), owner)
        try:
            await self.workspaces.finish_removal(owner, workspace_id)
        except WorkspaceError as exc:
            if exc.status != 409 or not self.sandbox:
                raise
            try:
                response = await self.sandbox.delete(f"/projects/{owner}/{workspace_id}/sandboxes", timeout=20)
                response.raise_for_status()
            except httpx.HTTPError:
                raise WorkspaceError(503, "项目正在等待沙箱回收。") from None
            await self.workspaces.finish_removal(owner, workspace_id)

    def _notify(self, key: str, *, snapshot: bool = True) -> None:
        if channel := self._channels.get(key):
            channel.notify(snapshot=snapshot)

    async def list(self, owner: str) -> SessionList:
        titling = set(self._titles)
        live_sessions = {key for key, _ in self._live}
        records = await self.store.list_conversations(scope=owner)
        summaries = []
        for record in records:
            item = session_summary(record, self._live, self._titles)
            if record.conversation_id in titling or (record.head_id is None and record.conversation_id in live_sessions):
                item.title_pending = True
            summaries.append(item)
        return SessionList(sessions=sorted(summaries, key=lambda item: item.updated_at, reverse=True))

    async def _detail(self, record: ConversationRecord) -> SessionDetail:
        entries = await self.store.read_history(record.head_id)
        summary = session_summary(record, self._live, self._titles)
        return session_detail(record, entries, summary, self._live)

    async def detail(self, session_id: UUID, owner: str) -> SessionDetail | None:
        key = str(session_id)
        async with self._edits.setdefault(key, asyncio.Lock()):
            record = await self.store.owned_record(key, owner)
            return await self._detail(record) if record is not None else None

    async def reply(self, owner: str, body: ChatRequest, agent: Agent[None, str],
                    resolve_model: ModelResolver) -> ChatResponse | None:
        session_id = body.session_id or uuid4()
        key = str(session_id)
        if body.session_id is not None and await self.store.owned_record(key, owner) is None:
            raise UnknownSession
        pending = self._generate_reply(key, owner, body, agent, resolve_model)
        try:
            output = await self._start_reply(key, pending, owner, body.workspace_id if body.session_id is None else None)
        except asyncio.CancelledError:
            if await self.store.was_deleted(key, owner):
                raise SessionDeleted(key) from None
            raise
        return ChatResponse(session_id=session_id, reply=output) if output is not None else None

    async def _generate_reply(self, key: str, owner: str, body: ChatRequest, agent: Agent[None, str],
                              resolve_model: ModelResolver) -> str | None:
        async with self._lock_for(key):
            record = await self.store.owned_record(key, owner) if body.session_id else None
            files = await select_workspace(self.workspaces, owner, record, body.workspace_id,
                                           "workspace_id" in body.model_fields_set)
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
            tools = prepare_tools(files=files, sandbox=self.sandbox, owner=owner, executions=executions)
            run = ChatRun(agent, owner, key, model, files, tools)
            result = await run.reply(body.message, conversation)

            result.response.metadata = {**(result.response.metadata or {}), "moegal_model": choice.model_dump(),
                                        "moegal_executions": [card.model_dump() for card in executions]}
            if files and record is None:
                result.response.metadata["moegal_workspace_id"] = str(files.workspace_id)
            await self.store.save(result, scope=owner)
            if first_answer:
                self._start_title(key, body.message, result.output, expected_title=existing_title)
            else:
                self._notify(key)
            return result.output

    async def submit(self, owner: str, key: str, tid: str, body: TurnInput, agent: Agent[None, str],
                     resolve_model: ModelResolver) -> SessionDetail | None:
        edit = self._edits.setdefault(key, asyncio.Lock())
        selection = None
        while True:
            async with edit:
                record = await self.store.owned_record(key, owner)
                if record is None:
                    if await self.store.was_deleted(key, owner):
                        raise SessionDeleted(key)
                    if not body.create_session:
                        return None
                files = await select_workspace(self.workspaces, owner, record, body.workspace_id,
                                               "workspace_id" in body.model_fields_set)
                detail = await self._detail(record) if record else None
                existing = next((t for t in detail.turns if t.id == tid), None) if detail else None
                if existing and body.attempt == existing.attempt:
                    if existing.user == body.message and existing.model.id == (body.model or DEFAULT_MODEL):
                        return detail
                    raise ConversationConflict(key)
                if existing:
                    if existing.status != "failed" or body.attempt != existing.attempt + 1:
                        raise ConversationConflict(key)
                elif body.attempt != 1 or (record and body.create_session):
                    raise ConversationConflict(key)

                if selection is not None:
                    choice, model = selection
                    turn = Turn(id=tid, user=body.message, assistant="", model=choice, status="streaming",
                                attempt=body.attempt, created_at=existing.created_at if existing else datetime.now(UTC),
                                executions=existing.executions if existing else [])
                    async def changed():
                        card = turn.executions[-1]
                        if card.status == "running" and card.preamble is None:
                            card.preamble, turn.assistant = turn.assistant, ""
                        self._notify(key)
                        async with self._edits.setdefault(key, asyncio.Lock()):
                            current = await self.store.owned_record(key, owner)
                            metadata = dict(current.metadata or {}) if current else {}
                            pending = metadata.get("moegal_turns", {})
                            if tid in pending and pending[tid]["attempt"] == turn.attempt:
                                pending[tid] = turn.model_dump(mode="json")
                                await self.store.update(key, metadata=metadata)
                    tools = prepare_tools(files=files, sandbox=self.sandbox, owner=owner,
                                          executions=turn.executions, on_change=changed)
                    return await self._queue_turn(ChatRun(agent, owner, key, model, files, tools), record, detail, turn)
            # Model discovery can wait on the upstream. Allow a delete or retry to win during that wait.
            selection = await resolve_model()

    async def _queue_turn(self, run: ChatRun, record: ConversationRecord | None, detail: SessionDetail | None,
                          turn: Turn) -> SessionDetail:
        key = run.session_id
        metadata = dict(record.metadata or {}) if record else {}
        metadata.setdefault("moegal_turns", {})[turn.id] = turn.model_dump(mode="json")
        metadata["moegal_sent_at"] = datetime.now(UTC).isoformat()
        if record is None:
            if run.files:
                metadata["workspace_id"] = str(run.files.workspace_id)
            record = ConversationRecord(conversation_id=key, scope=run.owner, head_id=None, title=first_title(turn.user), metadata=metadata)
            await self.store.write_record(record, expected_revision=None)
        else:
            record = await self.store.update(key, metadata=metadata)
        self._live[key, turn.id] = turn
        self._start_reply(key, self._stream_reply(run, turn, record.title), run.owner, run.files.workspace_id if run.files else None)
        self._notify(key)
        turns = [t for t in detail.turns if t.id != turn.id] if detail else []
        return SessionDetail(**session_summary(record, self._live, self._titles).model_dump(),
                             turns=sorted([*turns, turn.model_copy()], key=lambda t: t.created_at))

    async def _generate_turn(self, run: ChatRun, turn: Turn, conversation: Conversation):
        if turn.attempt > 1 and turn.executions:
            return await run.answer_from_commands(turn.user, conversation, turn.id, turn.executions, [])
        with capture_run_messages() as captured:
            try:
                async with run.stream(turn.user, conversation, turn.id) as events:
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
                    raise UnexpectedModelBehavior("Incomplete model response")
                return result
            except (UnexpectedModelBehavior, ModelConnectionError, ModelRequestTimeout):
                if not any(card.status == "completed" for card in turn.executions):
                    raise
        return await run.answer_from_commands(turn.user, conversation, turn.id, turn.executions, captured)

    async def _stream_reply(self, run: ChatRun, turn: Turn, expected_title: str | None) -> None:
        key = run.session_id
        try:
            async with self._lock_for(key):
                conversation = await self.store.load(key, scope=run.owner)
                assert conversation is not None
                first = not conversation.messages
                result = await self._generate_turn(run, turn, conversation)
                if result.response.state != "complete" or not result.output.strip():
                    raise UnexpectedModelBehavior("Incomplete model response")
                result.response.metadata = {
                    **(result.response.metadata or {}), "moegal_model": turn.model.model_dump(),
                    "moegal_executions": [card.model_dump() for card in turn.executions],
                    "moegal_turn_id": turn.id, "moegal_attempt": turn.attempt, "moegal_sent_at": turn.created_at.isoformat(),
                }
                await self.store.save(result)
                turn.assistant, turn.status = result.output, "completed"
                if first:
                    self._start_title(key, turn.user, result.output, expected_title=expected_title)
        except asyncio.CancelledError:
            turn.error = "interrupted"
            raise
        except Exception as exc:
            turn.error = "model_unavailable" if isinstance(exc, ModelNotFoundError) else "generation_failed"
            logger.warning("Reply generation for %s failed (%s)", key, type(exc).__name__)
        finally:
            if turn.status != "completed":
                turn.status = "failed"
                turn.error = turn.error or "interrupted"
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

    def _start_title(self, session_id: str, question: str, answer: str, *, expected_title: str | None = None) -> None:
        self._titles[session_id] = asyncio.create_task(
            self._generate_title(session_id, question, answer, expected_title or first_title(question)))
        self._notify(session_id)

    async def _generate_title(self, session_id: str, question: str, answer: str, expected_title: str) -> None:
        try:
            prompt = json.dumps({"提问": question[:1600], "回复": answer[:2000]}, ensure_ascii=False)
            assert self._title_agent is not None
            async with asyncio.timeout(30):
                result = await self._title_agent.run(prompt)
            title = " ".join(result.output.split()).strip('“”"').strip()[:40]
            if title:
                async with self._edits.setdefault(session_id, asyncio.Lock()):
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

    async def close(self) -> None:
        workers = list(self._workers)
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        tasks = list(self._titles.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
