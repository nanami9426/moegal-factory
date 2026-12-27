"""数据访问中两种 SQL 方言的差异。业务数据一律通过绑定参数传入。"""

from dataclasses import dataclass
from typing import Literal

from . import Connection, Executor
from .sqlite import SQLiteConnection, SQLitePool


@dataclass(frozen=True)
class Dialect:
    """SDK 表名及数据库原生表达式，均由服务端固定。

    Args:
        records: SDK 的会话表。
        entries: SDK 的历史条目表。
        update: 读取并锁定将要修改的行。
        share: 保护已读取的行不被并发修改。
        greatest: 取多个值中的最大值。
        queued: 查询待发消息与待压缩会话的条件。
        admitted: 判断任务从排队进入执行的条件。
    """

    records: str
    entries: str
    update: str
    share: str
    greatest: str
    queued: str
    admitted: str

    @property
    def metadata(self) -> str:
        return "metadata" if self is SQLITE else "metadata::jsonb"

    def contains(self, index: int) -> str:
        """判断字段是否在第 index 个参数的字符串列表中。"""
        if self is SQLITE:
            return f"IN (SELECT value FROM json_each(${index}))"
        return f"=ANY(${index}::text[])"

    def ago(self, hours: int) -> str:
        """按 UTC 比较草稿有效期。SQLite 的时间文本使用固定宽度和时区。"""
        if self is SQLITE:
            return f"strftime('%Y-%m-%dT%H:%M:%f000+00:00','now','-{hours} hours')"
        return f"now()-interval '{hours} hours'"


POSTGRES = Dialect(
    records="moegal_conv_records", entries="moegal_conv_entries",
    update=" FOR UPDATE", share=" FOR SHARE", greatest="GREATEST",
    queued="metadata::jsonb ? 'moegal_queue' OR metadata::jsonb ? 'moegal_compact_pending'",
    admitted="snapshot->>'queued'='true'",
)
SQLITE = Dialect(
    records="conversation_records", entries="conversation_entries",
    update="", share="", greatest="max",
    queued="json_type(metadata,'$.moegal_queue') IS NOT NULL OR json_type(metadata,'$.moegal_compact_pending') IS NOT NULL",
    admitted="json_extract(snapshot,'$.queued')=1",
)


def sql(db: Executor) -> Dialect:
    """在数据库边界选择方言，同一业务操作不得自行选择数据来源。"""
    return SQLITE if isinstance(db, (SQLitePool, SQLiteConnection)) else POSTGRES


async def lock_resource(db: Connection, key: str, kind: Literal["session", "workspace", "uploads"]) -> None:
    """保护同一资源的并发更新。SQLite 在 BEGIN IMMEDIATE 时已经获得写锁。

    Args:
        db: 当前写事务。
        key: 会话、项目或上传范围 ID。
        kind: 资源类别，沿用历史 PostgreSQL 咨询锁编号。
    """
    if sql(db) is POSTGRES:
        salt = {"session": 1, "workspace": 2, "uploads": 3}[kind]
        await db.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,$2))", key, salt)


async def mark_cleanup(db: Connection, owner: str, session: str, *, unbound_only: bool = False) -> bool:
    """把目录登记转为可重试的清理记录，转移过程在持有会话锁的事务内完成。

    Args:
        db: 持有会话锁的连接。
        owner: 会话所属账号。
        session: 要清理的普通会话。
        unbound_only: 同步提问失败时，已有历史或任务接管的目录仍需保留。
    """
    guard = ""
    if unbound_only:
        guard = f"""
            AND NOT EXISTS(SELECT 1 FROM {sql(db).records} WHERE conversation_id=$2)
            AND NOT EXISTS(SELECT 1 FROM moegal_jobs WHERE owner=$1 AND session_id=$2 AND NOT discarded)
        """
    rows = await db.fetch(
        f"""DELETE FROM moegal_session_upload_dirs WHERE owner=$1 AND session_id=$2 {guard}
            RETURNING execution_environment""", owner, session,
    )
    if rows:
        await db.executemany(
            """INSERT INTO moegal_upload_cleanup(owner,session_id,execution_environment)
               VALUES($1,$2,$3) ON CONFLICT DO NOTHING""",
            [(owner, session, row["execution_environment"]) for row in rows],
        )
    return bool(rows)
