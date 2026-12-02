import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID, uuid4
from weakref import WeakValueDictionary

from pydantic import BaseModel

from .files import WorkspaceError, WorkspaceFiles, file_errors, safe_stat


class Workspace(BaseModel):
    id: UUID
    name: str
    created_at: datetime


class Workspaces:
    def __init__(self, database: Path):
        self.database = database
        self.root = Path(os.environ.get("MOEGAL_WORKSPACE_ROOT") or database.parent / "workspaces").resolve()
        self._locks = WeakValueDictionary()
        self._registry_lock = Lock()
        with closing(sqlite3.connect(database)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS workspaces (
                    id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES users(id),
                    name TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS workspaces_owner ON workspaces(owner_id, created_at);
            """)

    def list(self, owner: str) -> list[Workspace]:
        with closing(sqlite3.connect(self.database)) as db:
            rows = db.execute("SELECT id,name,created_at FROM workspaces WHERE owner_id=? ORDER BY created_at DESC",
                              (owner,)).fetchall()
        return [Workspace(id=row[0], name=row[1], created_at=row[2]) for row in rows]

    def create(self, owner: str, name: str) -> Workspace:
        item = Workspace(id=uuid4(), name=name, created_at=datetime.now(UTC))
        user_dir = self.root / str(UUID(owner))
        target = user_dir / str(item.id)
        with file_errors():
            self.root.mkdir(parents=True, exist_ok=True)
            safe_stat(self.root)
            user_dir.mkdir(exist_ok=True)
            safe_stat(user_dir)
            target.mkdir()
        try:
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("INSERT INTO workspaces VALUES (?, ?, ?, ?)",
                           (str(item.id), owner, name, item.created_at.isoformat()))
        except Exception:
            target.rmdir()
            raise
        return item

    def open(self, owner: str, workspace_id: UUID) -> WorkspaceFiles:
        with closing(sqlite3.connect(self.database)) as db:
            row = db.execute("SELECT 1 FROM workspaces WHERE id=? AND owner_id=?", (str(workspace_id), owner)).fetchone()
        if not row:
            raise WorkspaceError(404, "项目不存在。")
        with self._registry_lock:
            lock = self._locks.get(workspace_id)
            if lock is None:
                lock = self._locks[workspace_id] = Lock()
        return WorkspaceFiles(self.root, owner, workspace_id, lock)
