"""本机 SQLite 连接池。只有写连接可以修改数据，读连接通过 WAL 读取已提交版本。"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar
from uuid import UUID

from pydantic_ai_harness.conversation_store import SqliteConversationStore

from . import Row
from .sqlite_schema import OWNERSHIP, SCHEMA, SCHEMA_VERSION, trace_triggers

T = TypeVar("T")
sqlite3.register_converter("MOEGAL_TIME_TEXT", lambda raw: datetime.fromisoformat(raw.decode()))
sqlite3.register_converter("MOEGAL_ARRAY_TEXT", json.loads)
sqlite3.register_converter("MOEGAL_BOOL", lambda raw: raw == b"1")


def _timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _bindings(args: Sequence[Any]) -> dict[str, Any]:
    """按参数名称绑定 $1、$2 等占位符，编号顺序与 SQL 内出现的先后无关。"""
    values = {}
    for index, value in enumerate(args, start=1):
        if isinstance(value, datetime):
            value = _timestamp(value)
        elif isinstance(value, UUID):
            value = str(value)
        elif isinstance(value, (list, tuple)):
            value = json.dumps(value, ensure_ascii=False)
        values[str(index)] = value
    return values


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(
        path, timeout=5, isolation_level=None, check_same_thread=False, detect_types=sqlite3.PARSE_DECLTYPES,
    )
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=FULL")
        conn.create_function("now", 0, lambda: _timestamp(datetime.now(UTC)))
        conn.create_function("casefold", 1, str.casefold, deterministic=True)
        conn.create_function("json_overlay", 2, _overlay, deterministic=True)
        return conn
    except BaseException:
        conn.close()
        raise


def _overlay(existing: str, incoming: str) -> str:
    """轨迹清单按顶层字段替换，保留显式的 JSON null。"""
    return json.dumps({**json.loads(existing), **json.loads(incoming)}, ensure_ascii=False)


@contextmanager
def _exclusive_file(path: Path) -> Iterator[None]:
    """每个本机库只允许一个调度进程，进程崩溃后由操作系统释放文件锁。

    Args:
        path: 已规范化的 SQLite 主文件路径。锁文件保留在旁边，不能按是否存在判断占用。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("本机数据库已有 Harness 正在调度，请关闭重复实例。") from exc
        yield


def _claim(conn: sqlite3.Connection) -> None:
    """先核对归属与版本，避免将其他 SQLite 文件误当成本机业务库。"""
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    )}
    if tables:
        if "moegal_runtime" not in tables or conn.execute("SELECT mode FROM moegal_runtime").fetchall() != [("local",)]:
            raise ValueError("指定文件不是鸽酱本机数据库，请选择新的数据库路径。")
    if conn.execute("PRAGMA user_version").fetchone()[0] > SCHEMA_VERSION:
        raise ValueError("本机数据库由更高版本创建，请升级应用。")
    if conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
        raise ValueError("本机数据库无法启用 WAL，请使用可写的本地磁盘。")
    # 首次启动若在 SDK 建表时中断，下次仍可识别并继续初始化。
    if not tables:
        conn.executescript("BEGIN IMMEDIATE;" + OWNERSHIP + "COMMIT;")


async def finish_io(operation: Awaitable[T]) -> T:
    """请求取消时先等待已交给线程的 SQLite 操作退出，再回滚和归还连接。

    Args:
        operation: 单次数据库操作，不能延伸到模型请求或外部工具调用。
    """
    task = asyncio.ensure_future(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        raise


class SQLiteConnection:
    """一个独占借用的 SQLite 连接，SDK 与业务语句共用同一个原生事务。

    Args:
        raw: 可在工作线程使用、已启用外键检查的原生连接。
    """

    def __init__(self, raw: sqlite3.Connection) -> None:
        self.raw = raw
        self.conversations = SqliteConversationStore(connection=raw)
        self._depth = 0

    async def run(self, operation: Callable[..., T], *args: Any) -> T:
        return await finish_io(asyncio.to_thread(operation, *args))

    @asynccontextmanager
    async def transaction(
        self, *, isolation: str | None = None, readonly: bool = False,
    ) -> AsyncIterator[None]:
        """写事务提前取得写锁，内层操作只使用保存点，最外层统一提交。"""
        nested = self._depth > 0
        point = f"moegal_{self._depth}"
        begin = "BEGIN" if readonly else "BEGIN IMMEDIATE"
        self._depth += 1
        try:
            await self.execute(f"SAVEPOINT {point}" if nested else begin)
            yield
            await self.execute(f"RELEASE {point}" if nested else "COMMIT")
        except BaseException:
            if self.raw.in_transaction:
                if nested:
                    await self.execute(f"ROLLBACK TO {point}")
                    await self.execute(f"RELEASE {point}")
                else:
                    await self.run(self.raw.rollback)
            raise
        finally:
            self._depth -= 1

    def _execute(self, query: str, args: Sequence[Any]) -> str:
        with closing(self.raw.execute(query, _bindings(args))) as cursor:
            return f"{query.split(None, 1)[0]} {cursor.rowcount}"

    async def execute(self, query: str, *args: Any) -> str:
        return await self.run(self._execute, query, args)

    async def executemany(self, query: str, args: Iterable[Sequence[Any]]) -> None:
        def batch() -> None:
            self.raw.executemany(query, (_bindings(row) for row in args)).close()

        await self.run(batch)

    def _fetch(self, query: str, args: Sequence[Any]) -> list[Row]:
        cursor = self.raw.execute(query, _bindings(args))
        try:
            names = [field[0] for field in cursor.description]
            return [dict(zip(names, row, strict=True)) for row in cursor]
        finally:
            cursor.close()

    async def fetch(self, query: str, *args: Any) -> list[Row]:
        return await self.run(self._fetch, query, args)

    async def fetchrow(self, query: str, *args: Any) -> Row | None:
        rows = await self.fetch(query, *args)
        return rows[0] if rows else None

    async def fetchval(self, query: str, *args: Any) -> Any:
        row = await self.fetchrow(query, *args)
        return next(iter(row.values())) if row else None


class SQLitePool:
    """对本机实例提供异步写入队列和独立的只读连接。

    Args:
        writer: 已准备好表结构的写连接。
        readers: 只读连接，允许用户在后台任务更新期间读取会话。
    """

    def __init__(self, writer: SQLiteConnection, readers: list[SQLiteConnection]) -> None:
        self.writer = writer
        self._write_lock = asyncio.Lock()
        self._readers: asyncio.Queue[SQLiteConnection] = asyncio.Queue()
        for connection in readers:
            self._readers.put_nowait(connection)

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[SQLiteConnection]:
        async with self._write_lock:
            yield self.writer

    @asynccontextmanager
    async def read(self) -> AsyncIterator[SQLiteConnection]:
        connection = await self._readers.get()
        try:
            yield connection
        finally:
            self._readers.put_nowait(connection)

    async def execute(self, query: str, *args: Any) -> str:
        async with self.acquire() as db:
            return await db.execute(query, *args)

    async def executemany(self, query: str, args: Iterable[Sequence[Any]]) -> None:
        async with self.acquire() as db, db.transaction():
            await db.executemany(query, args)

    async def fetch(self, query: str, *args: Any) -> list[Row]:
        # UPDATE / INSERT ... RETURNING 也返回行，必须经写连接。
        async with (self.read() if query.lstrip().upper().startswith("SELECT") else self.acquire()) as db:
            return await db.fetch(query, *args)

    async def fetchrow(self, query: str, *args: Any) -> Row | None:
        rows = await self.fetch(query, *args)
        return rows[0] if rows else None

    async def fetchval(self, query: str, *args: Any) -> Any:
        row = await self.fetchrow(query, *args)
        return next(iter(row.values())) if row else None


@asynccontextmanager
async def sqlite_pool(path: Path) -> AsyncIterator[SQLitePool]:
    """核对数据库及调度权，初始化 SDK 和业务表，再提供本机读写。

    Args:
        path: 本机 SQLite 文件路径，不接收 PostgreSQL 连接串。
    """
    path = path.resolve()
    with _exclusive_file(path):
        async with AsyncExitStack() as stack:
            async def open_connection() -> SQLiteConnection:
                raw = await asyncio.to_thread(_connect, path)
                stack.push_async_callback(asyncio.to_thread, raw.close)
                return SQLiteConnection(raw)

            writer = await open_connection()
            await writer.run(_claim, writer.raw)
            await writer.conversations.read_records(limit=0)
            await writer.run(
                writer.raw.executescript,
                "BEGIN IMMEDIATE;" + SCHEMA + trace_triggers() + f"PRAGMA user_version={SCHEMA_VERSION}; COMMIT;",
            )
            readers = [await open_connection() for _ in range(2)]
            for db in readers:
                await db.conversations.read_records(limit=0)
                await db.execute("PRAGMA query_only=ON")
            yield SQLitePool(writer, readers)
