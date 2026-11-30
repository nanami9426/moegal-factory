import asyncio
import json
import logging
import os
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from uuid import UUID
from weakref import WeakValueDictionary

from pydantic import BaseModel
from pydantic_ai import Agent
from pydantic_ai.conversation_store import ConversationEntry, ConversationRecord
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, UserPromptPart
from pydantic_ai_harness.conversation_store import SqliteConversationStore

from .models import ModelOption

DEFAULT_DB_PATH = Path(__file__).resolve().parents[1] / "data" / "moegal.sqlite3"
logger = logging.getLogger(__name__)


class SessionSummary(BaseModel):
    session_id: UUID
    title: str
    updated_at: datetime
    title_pending: bool


class SessionList(BaseModel):
    sessions: list[SessionSummary]


class Turn(BaseModel):
    id: str
    user: str
    assistant: str
    model: ModelOption


class SessionDetail(BaseModel):
    session_id: UUID
    title: str
    turns: list[Turn]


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
        await super().write_record(record, new_entries=new_entries, expected_revision=expected_revision)


class Sessions:
    def __init__(self, title_agent: Agent[None, str]):
        self.store = ChatStore(database=os.environ.get("MOEGAL_DB_PATH") or DEFAULT_DB_PATH)
        self._title_agent = title_agent
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._titles: dict[str, asyncio.Task[None]] = {}

    def lock_for(self, session_id: str) -> asyncio.Lock:
        return self._locks.setdefault(session_id, asyncio.Lock())

    async def list(self) -> SessionList:
        pending = set(self._titles)
        records = await self.store.list_conversations()
        pending.update(self._titles)
        return SessionList(sessions=[
            SessionSummary(session_id=UUID(record.conversation_id), title=record.title or "新对话",
                           updated_at=record.updated_at, title_pending=record.conversation_id in pending)
            for record in records
        ])

    async def detail(self, session_id: UUID) -> SessionDetail | None:
        record = await self.store.read_record(str(session_id))
        if record is None:
            return None
        entries = await self.store.read_history(record.head_id)
        prompts: dict[str, str] = {}
        turns: list[Turn] = []
        for entry in entries:
            message = entry.message
            if not message.run_id:
                continue
            if prompt := user_text(message):
                prompts[message.run_id] = prompt
            elif isinstance(message, ModelResponse) and message.run_id in prompts:
                model = (message.metadata or {}).get("moegal_model")
                if model is not None:
                    turns.append(Turn(id=message.run_id, user=prompts.pop(message.run_id),
                                      assistant=message.text or "", model=model))
        return SessionDetail(session_id=session_id, title=record.title or "新对话", turns=turns)

    def start_title(self, session_id: str, question: str, answer: str) -> None:
        self._titles[session_id] = asyncio.create_task(self._generate_title(session_id, question, answer))

    async def _generate_title(self, session_id: str, question: str, answer: str) -> None:
        try:
            prompt = json.dumps({"提问": question[:1600], "回复": answer[:2000]}, ensure_ascii=False)
            async with asyncio.timeout(30):
                result = await self._title_agent.run(prompt)
            title = " ".join(result.output.split()).strip('“”"').strip()[:40]
            if title:
                async with self.lock_for(session_id):
                    write = asyncio.create_task(self.store.update(session_id, title=title,
                                                                  expected_title=first_title(question)))
                    try:
                        await asyncio.shield(write)
                    except asyncio.CancelledError:
                        # A SQLite worker thread already writing must close its handle before shutdown.
                        await write
                        raise
        except Exception as exc:
            logger.warning("Title generation for %s failed (%s)", session_id, type(exc).__name__)
        finally:
            self._titles.pop(session_id, None)

    async def close(self) -> None:
        tasks = list(self._titles.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
