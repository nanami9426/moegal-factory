import asyncio
import json
import logging
import sqlite3
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, TypeVar
from uuid import UUID
from weakref import WeakValueDictionary

from pydantic import BaseModel, Field, StringConstraints
from pydantic_ai import Agent
from pydantic_ai.conversation_store import ConversationConflict, ConversationEntry, ConversationRecord
from pydantic_ai.exceptions import ModelNotFoundError
from pydantic_ai.messages import (
    ModelMessage, ModelRequest, ModelResponse, PartDeltaEvent, PartStartEvent, TextPart, TextPartDelta,
    ThinkingPart, ThinkingPartDelta, UserPromptPart,
)
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai_harness.conversation_store import SqliteConversationStore

from .agent import DEFAULT_MODEL
from .database import database_path
from .harness import ChatRun, bound_workspace, select_workspace
from .workspaces.files import WorkspaceError
from .workspaces.store import Workspaces
from .models import ModelOption


logger = logging.getLogger(__name__)
ReplyT = TypeVar("ReplyT")


class UnknownSession(Exception):
    """The requested session is unavailable to the caller."""


class SessionDeleted(Exception):
    """A client retried a submission to a permanently deleted session."""


class SessionSummary(BaseModel):
    session_id: UUID
    workspace_id: UUID | None = None
    title: str
    updated_at: datetime
    title_pending: bool


class SessionList(BaseModel):
    sessions: list[SessionSummary]


class Turn(BaseModel):
    id: str
    user: str
    assistant: str
    thinking: str = ""
    model: ModelOption
    status: Literal["streaming", "completed", "failed"] = "completed"
    attempt: int = 1
    created_at: datetime
    thinking_started_at: datetime | None = None
    error: Literal["generation_failed", "model_unavailable", "interrupted"] | None = None


class SessionDetail(SessionSummary):
    turns: list[Turn]


class MessageInput(BaseModel):
    workspace_id: UUID | None = None
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] | None = None


class TurnInput(MessageInput):
    create_session: bool = False
    attempt: int = Field(default=1, ge=1)


class SessionChanges:
    def __init__(self):
        self.revision = 0
        self.changed = asyncio.Event()

    def notify(self, *, snapshot: bool) -> None:
        if snapshot:
            self.revision += 1
        self.changed.set()
        self.changed = asyncio.Event()


def user_text(message: ModelMessage) -> str | None:
    if isinstance(message, ModelRequest):
        for part in message.parts:
            if isinstance(part, UserPromptPart) and isinstance(part.content, str):
                return part.content
    return None


def first_title(prompt: str) -> str:
    text = " ".join(prompt.split())
    return text if len(text) <= 24 else text[:24] + "…"


class ChatStore(SqliteConversationStore):
    def install_workspace_guard(self) -> None:
        # The same transaction that saves a late first reply must observe the deletion marker.
        with self._connected() as conn:
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS moegal_block_removed_workspace
                BEFORE INSERT ON conversation_records
                WHEN EXISTS (SELECT 1 FROM moegal_deleted_workspaces
                             WHERE id=json_extract(NEW.metadata, '$.workspace_id'))
                BEGIN
                    SELECT RAISE(ABORT, 'workspace_removed');
                END
            """)

    def workspace_session_ids(self, owner: str, workspace_id: UUID) -> set[str]:
        with self._connected() as conn:
            return {row[0] for row in conn.execute(
                "SELECT conversation_id FROM conversation_records WHERE scope=? AND json_extract(metadata, '$.workspace_id')=?",
                (owner, str(workspace_id)))}

    async def owned_record(self, key: str, owner: str) -> ConversationRecord | None:
        record = await self.read_record(key)
        if record and record.scope != owner:
            raise UnknownSession
        return record

    def was_deleted(self, key: str, owner: str) -> bool:
        with self._connected() as conn:
            row = conn.execute("SELECT owner FROM moegal_deleted_sessions WHERE session_id = ?", (key,)).fetchone()
            if row and row[0] != owner:
                raise UnknownSession
            return row is not None

    def delete_session(self, key: str, owner: str) -> None:
        # The store cleans up shared history through a savepoint on this same connection.
        with self._connected() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT revision, scope FROM conversation_records WHERE conversation_id=?", (key,)).fetchone()
            tombstone = conn.execute("SELECT owner FROM moegal_deleted_sessions WHERE session_id=?", (key,)).fetchone()
            if (row and row[1] != owner) or (tombstone and tombstone[0] != owner):
                raise UnknownSession
            conn.execute("INSERT OR IGNORE INTO moegal_deleted_sessions VALUES (?, ?)", (key, owner))
            if row:
                SqliteConversationStore(connection=conn)._sync_delete_record(key, row[0])

    async def write_record(
        self, record: ConversationRecord, *, new_entries: Sequence[ConversationEntry] = (),
        expected_revision: str | None,
    ) -> None:
        # Commit the fallback title with the first turn, even if the process stops immediately.
        if expected_revision is None:
            for entry in new_entries:
                if prompt := user_text(entry.message):
                    record = replace(record, title=first_title(prompt))
                    break
            for entry in reversed(new_entries):
                if isinstance(entry.message, ModelResponse):
                    workspace = (entry.message.metadata or {}).get("moegal_workspace_id")
                    if workspace:
                        record = replace(record, metadata={**(record.metadata or {}), "workspace_id": workspace})
                    break
        try:
            await super().write_record(record, new_entries=new_entries, expected_revision=expected_revision)
        except sqlite3.IntegrityError as exc:
            if str(exc) == "workspace_removed":
                raise WorkspaceError(404, "项目不存在。") from None
            raise


class Sessions:
    def __init__(self, title_agent: Agent[None, str] | None, workspaces: Workspaces):
        self.workspaces = workspaces
        self.store = ChatStore(database=database_path())
        self._title_agent = title_agent
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._edits: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._channels: WeakValueDictionary[str, SessionChanges] = WeakValueDictionary()
        self._live: dict[tuple[str, str], Turn] = {}
        self._workers: dict[asyncio.Task[Any], tuple[str, str, UUID | None]] = {}
        self._titles: dict[str, asyncio.Task[None]] = {}

    def lock_for(self, session_id: str) -> asyncio.Lock:
        return self._locks.setdefault(session_id, asyncio.Lock())

    def start_reply(self, key: str, run: Coroutine[Any, Any, ReplyT], owner: str, workspace_id: UUID | None) -> asyncio.Task[ReplyT]:
        task = asyncio.create_task(run)
        self._workers[task] = (key, owner, workspace_id)
        task.add_done_callback(self._workers.pop)
        return task

    async def delete(self, session_id: UUID, owner: str) -> None:
        key = str(session_id)
        async with self._edits.setdefault(key, asyncio.Lock()):
            await asyncio.to_thread(self.store.delete_session, key, owner)
            tasks = [task for task, (session_key, _, _) in self._workers.items() if session_key == key]
            if title := self._titles.pop(key, None):
                tasks.append(title)
            for task in tasks:
                task.cancel()
            for live_key in [item for item in self._live if item[0] == key]:
                del self._live[live_key]
            self.notify(key)
        # Cancelled generators finish under the edit lock, so join them after releasing it.
        await asyncio.gather(*tasks, return_exceptions=True)

    async def delete_workspace(self, workspace_id: UUID, owner: str) -> None:
        if not await asyncio.to_thread(self.workspaces.begin_removal, owner, workspace_id):
            return
        keys = await asyncio.to_thread(self.store.workspace_session_ids, owner, workspace_id)
        # A synchronous /chat request may still be generating its first, as-yet unsaved reply.
        keys.update(key for key, account, project in self._workers.values() if account == owner and project == workspace_id)
        for key in keys:
            await self.delete(UUID(key), owner)
        await asyncio.to_thread(self.workspaces.finish_removal, owner, workspace_id)

    def notify(self, key: str, *, snapshot: bool = True) -> None:
        if channel := self._channels.get(key):
            channel.notify(snapshot=snapshot)

    def _summary(self, record: ConversationRecord) -> SessionSummary:
        key = record.conversation_id
        metadata = record.metadata or {}
        sent_at = metadata.get("moegal_sent_at")
        waiting = record.head_id is None and any((key, tid) in self._live for tid in metadata.get("moegal_turns", {}))
        updated_at = max(record.updated_at, datetime.fromisoformat(sent_at)) if sent_at else record.updated_at
        return SessionSummary(session_id=UUID(key), workspace_id=bound_workspace(record), title=record.title or "新对话", updated_at=updated_at,
                              title_pending=waiting or key in self._titles)

    async def list(self, owner: str) -> SessionList:
        titling = set(self._titles)
        live_sessions = {key for key, _ in self._live}
        records = await self.store.list_conversations(scope=owner)
        summaries = []
        for record in records:
            item = self._summary(record)
            if record.conversation_id in titling or (record.head_id is None and record.conversation_id in live_sessions):
                item.title_pending = True
            summaries.append(item)
        return SessionList(sessions=sorted(summaries, key=lambda item: item.updated_at, reverse=True))

    async def _detail(self, record: ConversationRecord) -> SessionDetail:
        entries = await self.store.read_history(record.head_id)
        prompts: dict[str, str] = {}
        turns: dict[str, Turn] = {}
        for entry in entries:
            message = entry.message
            if not message.run_id:
                continue
            if prompt := user_text(message):
                prompts[message.run_id] = prompt
            elif isinstance(message, ModelResponse) and message.run_id in prompts:
                metadata = message.metadata or {}
                model = metadata.get("moegal_model")
                if model is not None:
                    turns[message.run_id] = Turn(
                        id=message.run_id, user=prompts.pop(message.run_id),
                        assistant=message.text or "", thinking=message.thinking or "",
                        model=model, attempt=metadata.get("moegal_attempt", 1),
                        created_at=metadata.get("moegal_sent_at", message.timestamp),
                    )
        for tid, value in (record.metadata or {}).get("moegal_turns", {}).items():
            if tid in turns:
                continue  # The result was committed before its pending entry was cleaned up.
            live = self._live.get((record.conversation_id, tid))
            turn = live.model_copy() if live else Turn.model_validate(value)
            if live is None and turn.status == "streaming":
                turn.status, turn.error = "failed", "interrupted"
            turns[tid] = turn
        return SessionDetail(**self._summary(record).model_dump(),
                             turns=sorted(turns.values(), key=lambda turn: turn.created_at))

    async def detail(self, session_id: UUID, owner: str) -> SessionDetail | None:
        key = str(session_id)
        async with self._edits.setdefault(key, asyncio.Lock()):
            record = await self.store.owned_record(key, owner)
            return await self._detail(record) if record is not None else None

    async def submit(self, owner: str, key: str, tid: str, body: TurnInput, agent: Agent[None, str],
                     resolve_model: Callable[[], Awaitable[tuple[ModelOption, OpenAIChatModel | None]]]) -> SessionDetail | None:
        edit = self._edits.setdefault(key, asyncio.Lock())
        selection = None
        while True:
            async with edit:
                record = await self.store.owned_record(key, owner)
                if record is None:
                    if await asyncio.to_thread(self.store.was_deleted, key, owner):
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
                                attempt=body.attempt, created_at=existing.created_at if existing else datetime.now(UTC))
                    return await self._queue_turn(ChatRun(agent, owner, key, model, files), record, detail, turn)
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
        self.start_reply(key, self._generate(run, turn, record.title), run.owner, run.files.workspace_id if run.files else None)
        self.notify(key)
        turns = [t for t in detail.turns if t.id != turn.id] if detail else []
        return SessionDetail(**self._summary(record).model_dump(),
                             turns=sorted([*turns, turn.model_copy()], key=lambda t: t.created_at))

    async def _generate(self, run: ChatRun, turn: Turn, expected_title: str | None) -> None:
        key = run.session_id
        try:
            async with self.lock_for(key):
                conversation = await self.store.load(key, scope=run.owner)
                assert conversation is not None
                first = not conversation.messages
                async with run.stream(turn.user, conversation, turn.id) as events:
                    async for event in events:
                        match event:
                            case PartStartEvent(part=TextPart(content=text)) | PartDeltaEvent(delta=TextPartDelta(content_delta=text)):
                                turn.assistant += text
                                self.notify(key, snapshot=False)
                            case (PartStartEvent(part=ThinkingPart(content=text))
                                  | PartDeltaEvent(delta=ThinkingPartDelta(content_delta=text))) if text is not None:
                                first_thought = turn.thinking_started_at is None
                                if first_thought:
                                    turn.thinking_started_at = datetime.now(UTC)
                                elif isinstance(event, PartStartEvent):
                                    turn.thinking += "\n\n"
                                turn.thinking += text
                                self.notify(key, snapshot=first_thought)
                    result = events.result
                if result is None or result.response.state != "complete" or not result.output.strip():
                    raise ValueError("Incomplete model response")
                result.response.metadata = {
                    **(result.response.metadata or {}), "moegal_model": turn.model.model_dump(),
                    "moegal_attempt": turn.attempt, "moegal_sent_at": turn.created_at.isoformat(),
                }
                await self.store.save(result)
                turn.assistant, turn.status = result.output, "completed"
                if first:
                    self.start_title(key, turn.user, result.output, expected_title=expected_title)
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
                self.notify(key)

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

    async def events(self, session_id: UUID, owner: str) -> AsyncGenerator[str, None]:
        key = str(session_id)
        channel = self._channels.setdefault(key, SessionChanges())
        revision = -1
        offsets: dict[str, tuple[int, int]] = {}
        while True:
            changed = channel.changed
            if revision != channel.revision:
                revision = channel.revision
                detail = await self.detail(session_id, owner)
                if detail is None:
                    yield "data: " + json.dumps({"type": "deleted", "session_id": key}) + "\n\n"
                    return
                if revision != channel.revision:
                    revision = -1
                    continue
                offsets = {t.id: (len(t.thinking), len(t.assistant)) for t in detail.turns if t.status == "streaming"}
                yield 'data: {"type":"snapshot","session":' + detail.model_dump_json() + '}\n\n'
                if not offsets and not detail.title_pending:
                    return
            else:
                for tid, (thinking_offset, answer_offset) in offsets.items():
                    turn = self._live.get((key, tid))
                    if turn is None:
                        continue
                    thinking, answer = turn.thinking, turn.assistant
                    offsets[tid] = (len(thinking), len(answer))
                    for kind, content, offset in (("thinking_delta", thinking, thinking_offset), ("delta", answer, answer_offset)):
                        if len(content) > offset:
                            payload = {"type": kind, "turn_id": tid, "text": content[offset:]}
                            yield "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"
            try:
                await asyncio.wait_for(changed.wait(), timeout=15)
            except TimeoutError:
                yield ": keep-alive\n\n"

    def start_title(self, session_id: str, question: str, answer: str, *, expected_title: str | None = None) -> None:
        self._titles[session_id] = asyncio.create_task(
            self._generate_title(session_id, question, answer, expected_title or first_title(question)))
        self.notify(session_id)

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
            self.notify(session_id)

    async def close(self) -> None:
        workers = list(self._workers)
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        tasks = list(self._titles.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
