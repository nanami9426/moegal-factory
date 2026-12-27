"""在同一条数据库连接上组合 SDK 会话操作和鸽酱的业务事务。"""

from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from typing import TypeVar

from pydantic_ai.conversation_store import (
    ConversationDetails, ConversationEntry, ConversationRecord, ConversationStore,
)
from pydantic_ai_harness.conversation_store import PostgresConversationStore

from . import Connection, Pool, reader
from .sqlite import SQLiteConnection, SQLitePool, finish_io

T = TypeVar("T")


class _BoundPostgres:
    """让 SDK 的嵌套事务使用调用方连接，防止聊天与任务回执分别提交。

    Args:
        db: 当前业务事务持有的 PostgreSQL 连接。
    """

    def __init__(self, db: Connection) -> None:
        self.db = db

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[Connection]:
        yield self.db


async def on_connection(db: Connection, operation: Callable[[ConversationStore], Awaitable[T]]) -> T:
    """用调用方的事务操作会话，SQLite 的 SDK 保存点不得跨连接或跨任务。

    Args:
        db: 持有当前事务的连接。
        operation: 调用 SDK 存储接口的单个操作。
    """
    if isinstance(db, SQLiteConnection):
        return await finish_io(operation(db.conversations))
    return await operation(PostgresConversationStore(_BoundPostgres(db), table="moegal"))


class StoredConversations(ConversationStore):
    """为上层会话逻辑提供统一的历史查询、元数据修改和事务绑定。

    Args:
        pool: 当前实例的数据库连接池。
        connection: 可选的外部事务连接，例如在附件绑定和压缩提交时使用。
    """

    def __init__(self, pool: Pool, connection: Connection | None = None) -> None:
        self._pool = pool
        self._bound = connection
        self._postgres = None if isinstance(pool, SQLitePool) else PostgresConversationStore(pool, table="moegal")

    @asynccontextmanager
    async def writing(self) -> AsyncIterator[Connection]:
        if self._bound is not None:
            yield self._bound
        else:
            async with self._pool.acquire() as db, db.transaction():
                yield db

    async def _invoke(
        self, operation: Callable[[ConversationStore], Awaitable[T]], *, write: bool = False,
    ) -> T:
        if self._bound is not None:
            return await on_connection(self._bound, operation)
        if self._postgres is not None:
            return await operation(self._postgres)
        async with (self._pool.acquire() if write else reader(self._pool)) as db:
            return await on_connection(db, operation)

    async def read_record(self, conversation_id: str) -> ConversationRecord | None:
        return await self._invoke(lambda store: store.read_record(conversation_id))

    async def read_records(
        self, *, scope: str | None = None, limit: int | None = None,
    ) -> Sequence[ConversationRecord]:
        return await self._invoke(lambda store: store.read_records(scope=scope, limit=limit))

    async def read_entry(self, entry_id: str) -> ConversationEntry:
        return await self._invoke(lambda store: store.read_entry(entry_id))

    async def read_history(
        self, head_id: str | None, *, limit: int | None = None,
    ) -> list[ConversationEntry]:
        return await self._invoke(lambda store: store.read_history(head_id, limit=limit))

    async def write_details(
        self,
        conversation_id: str,
        details: ConversationDetails,
        *,
        expected_revision: str,
        expected: ConversationDetails | None = None,
    ) -> ConversationRecord:
        return await self._invoke(
            lambda store: store.write_details(
                conversation_id, details, expected_revision=expected_revision, expected=expected,
            ), write=True,
        )

    async def delete_record(self, conversation_id: str, *, expected_revision: str) -> None:
        await self._invoke(
            lambda store: store.delete_record(conversation_id, expected_revision=expected_revision), write=True,
        )
