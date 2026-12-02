import os
import sqlite3
from contextlib import closing
from pathlib import Path


def database_path() -> Path:
    return Path(os.environ.get("MOEGAL_DB_PATH") or Path(__file__).resolve().parents[1] / "data" / "moegal.sqlite3")


def migrate_chat_ownership(path: Path) -> None:
    """Remove single-user chat data exactly once, before any routes accept traffic."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TABLE IF NOT EXISTS moegal_migrations (version INTEGER PRIMARY KEY)")
        if conn.execute("SELECT 1 FROM moegal_migrations WHERE version=1").fetchone():
            return
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        # Early streaming versions kept prompts and partial replies in their own table.
        conn.execute("DROP TABLE IF EXISTS moegal_turns")
        for table in ("conversation_branches", "conversation_records", "conversation_entries",
                      "conversation_messages", "media"):
            if table in tables:
                conn.execute(f"DELETE FROM {table}")
        conn.execute("DROP TABLE IF EXISTS moegal_deleted_sessions")
        conn.execute("CREATE TABLE moegal_deleted_sessions (session_id TEXT PRIMARY KEY, owner TEXT NOT NULL)")
        conn.execute("INSERT INTO moegal_migrations VALUES (1)")
