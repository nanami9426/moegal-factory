"""业务存储协议。PostgreSQL 由 asyncpg 实现，SQLite 在本机工作线程中执行。"""

from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, Protocol, TypeAlias

import asyncpg
import sqlite3

Row: TypeAlias = Mapping[str, Any]
DATABASE_ERRORS = (asyncpg.PostgresError, sqlite3.Error)
TRANSIENT_ERRORS = (
    asyncpg.PostgresConnectionError, asyncpg.DeadlockDetectedError, asyncpg.SerializationError,
    sqlite3.OperationalError, OSError, TimeoutError,
)


class Executor(Protocol):
    """两种数据库共用的参数化语句接口。参数使用 $1、$2 等编号，允许重复和乱序。"""

    async def execute(self, query: str, *args: Any) -> str: ...
    async def executemany(self, query: str, args: Iterable[Sequence[Any]]) -> None: ...
    async def fetch(self, query: str, *args: Any) -> list[Row]: ...
    async def fetchrow(self, query: str, *args: Any) -> Row | None: ...
    async def fetchval(self, query: str, *args: Any) -> Any: ...


class Connection(Executor, Protocol):
    """借用期间独占的连接。嵌套事务必须使用保存点。"""

    def transaction(
        self, *, isolation: str | None = None, readonly: bool = False,
    ) -> AbstractAsyncContextManager[Any]: ...


class Pool(Executor, Protocol):
    """业务库入口，单条语句由池执行，多步操作须显式借用同一条连接。"""

    def acquire(self) -> AbstractAsyncContextManager[Connection]: ...


@asynccontextmanager
async def reader(pool: Pool) -> AsyncIterator[Connection]:
    """读取可与 SQLite 的单个写事务并行。PostgreSQL 共用原有连接池。"""
    from .sqlite import SQLitePool

    async with (pool.read() if isinstance(pool, SQLitePool) else pool.acquire()) as db:
        yield db
