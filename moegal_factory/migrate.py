"""Import a consistent snapshot of the multi-user SQLite database into an empty PostgreSQL database."""

import argparse
import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import asyncpg
from pydantic_ai_harness.media import PostgresMediaStore

from .chat.store import ChatStore
from .config import Settings
from .database import initialize


async def import_snapshot(path: Path, pool: asyncpg.Pool) -> dict[str, int]:
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
        source.execute("BEGIN")
        tables = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "moegal_migrations" not in tables or not source.execute(
            "SELECT 1 FROM moegal_migrations WHERE version=1"
        ).fetchone():
            raise ValueError("需要已完成多用户升级的 SQLite 备份")
        if source.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("SQLite 备份完整性检查失败")
        await initialize(pool)
        await ChatStore(pool).install_guard()
        await PostgresMediaStore(pool, table="moegal_media")._ensure_schema()
        async with pool.acquire() as db, db.transaction():
            counts = {}

            async def copy(table, columns, *, target=None, query=None, convert=tuple):
                target = target or table
                await db.execute(f"LOCK TABLE {target} IN EXCLUSIVE MODE")
                if await db.fetchval(f"SELECT EXISTS(SELECT 1 FROM {target})"):
                    raise ValueError(f"目标表已有数据: {target}")
                count = source.execute(f"SELECT count(*) FROM {table}").fetchone()[0] if table in tables else 0
                if count:
                    rows = source.execute(query or f"SELECT {','.join(columns)} FROM {table}")
                    await db.copy_records_to_table(target, columns=columns, records=(convert(r) for r in rows))
                if await db.fetchval(f"SELECT count(*) FROM {target}") != count:
                    raise ValueError(f"迁移行数不匹配: {table}")
                counts[table] = count

            await copy("users", ("id", "username", "name_key", "password_hash"))
            await copy("login_sessions", ("digest", "user_id", "expires"))
            await copy("login_attempts", ("source", "attempts", "expires"))
            await copy("workspaces", ("id", "owner_id", "name", "created_at", "state"),
                       query="SELECT id,owner_id,name,created_at FROM workspaces",
                       convert=lambda r: (*r[:3], datetime.fromisoformat(r[3]), "active"))
            await copy("moegal_deleted_sessions", ("session_id", "owner"))
            await copy("moegal_deleted_workspaces", ("id", "owner_id"))
            await db.execute("""UPDATE workspaces SET state='removing'
                WHERE id IN (SELECT id FROM moegal_deleted_workspaces)""")
            await copy("media", ("sha256", "media_type", "bytes", "size_bytes", "metadata"), target="moegal_media")
            await copy("conversation_messages", ("sha256", "message"), target="moegal_conv_messages")
            # PostgreSQL uses the root entry to serialize writes to each shared conversation tree.
            await copy("conversation_entries", ("id", "parent_id", "kind", "sha256", "root_id"),
                       target="moegal_conv_entries", query="""
                WITH RECURSIVE tree(id,parent_id,kind,sha256,root_id) AS (
                    SELECT id,parent_id,kind,sha256,id FROM conversation_entries WHERE parent_id IS NULL
                    UNION ALL SELECT e.id,e.parent_id,e.kind,e.sha256,t.root_id
                    FROM conversation_entries e JOIN tree t ON e.parent_id=t.id
                ) SELECT * FROM tree""")
            await copy("conversation_records", ("conversation_id", "revision", "head_id", "scope", "updated_at",
                                                "record", "title", "metadata"), target="moegal_conv_records",
                       convert=lambda r: (*r[:4], datetime.fromtimestamp(r[4], UTC), *r[5:]))
            await copy("conversation_branches", ("conversation_id", "entry_id"), target="moegal_conv_branches")
            return counts


async def main(path: Path):
    dsn = Settings.load().database.dsn.get_secret_value()
    async with asyncpg.create_pool(dsn, min_size=1, max_size=2, timeout=5) as pool:
        for table, count in (await import_snapshot(path, pool)).items():
            print(table, count)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    asyncio.run(main(parser.parse_args().snapshot))
