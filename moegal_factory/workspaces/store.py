from datetime import UTC, datetime
from uuid import UUID, uuid4, uuid5

import asyncpg
import httpx
from pydantic import BaseModel

from filesystem_service.contracts import WorkspaceError
from .client import WorkspaceFiles


class Workspace(BaseModel):
    id: UUID
    name: str
    created_at: datetime


class Workspaces:
    def __init__(self, pool: asyncpg.Pool, client: httpx.AsyncClient):
        self.pool = pool
        self.client = client

    async def list(self, owner: str) -> list[Workspace]:
        rows = await self.pool.fetch("""SELECT id,name,created_at FROM workspaces
                                     WHERE owner_id=$1 AND state='active' ORDER BY created_at DESC""", owner)
        return [Workspace(**row) for row in rows]

    async def create(self, owner: str, name: str, request_id: UUID | None = None) -> Workspace:
        key = str(uuid5(UUID(owner), str(request_id)) if request_id else uuid4())
        async with self.pool.acquire() as db, db.transaction():
            await db.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 2))", key)
            if await db.fetchval("SELECT 1 FROM moegal_deleted_workspaces WHERE id=$1", key):
                raise WorkspaceError(410, "项目已删除。")
            await db.execute("""INSERT INTO workspaces VALUES ($1,$2,$3,$4,'creating')
                ON CONFLICT (id) DO NOTHING""", key, owner, name, datetime.now(UTC))
            row = await db.fetchrow("SELECT * FROM workspaces WHERE id=$1 AND owner_id=$2", key, owner)
            if row is None or row["name"] != name:
                raise WorkspaceError(409, "项目创建请求冲突。")
        if row["state"] == "removing":
            raise WorkspaceError(410, "项目已删除。")
        item = Workspace(**row)
        if row["state"] == "creating":
            await self.finish_creation(owner, item.id)
        return item

    async def finish_creation(self, owner: str, workspace_id: UUID):
        await WorkspaceFiles(self.client, owner, workspace_id).request("PUT")
        active = await self.pool.fetchval("""UPDATE workspaces SET state='active'
            WHERE id=$1 AND owner_id=$2 AND state IN ('creating','active') RETURNING id""", str(workspace_id), owner)
        if not active:
            raise WorkspaceError(410, "项目已删除。")

    async def begin_removal(self, owner: str, workspace_id: UUID) -> bool:
        key = str(workspace_id)
        async with self.pool.acquire() as db, db.transaction():
            await db.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 2))", key)
            row = await db.fetchval("UPDATE workspaces SET state='removing' WHERE id=$1 AND owner_id=$2 RETURNING id",
                                    key, owner)
            if row:
                await db.execute("UPDATE moegal_uploads SET state='deleting' WHERE owner=$1 AND kind='project' AND scope=$2", owner, key)
                await db.execute("INSERT INTO moegal_deleted_workspaces VALUES ($1,$2) ON CONFLICT DO NOTHING", key, owner)
                return True
            if await db.fetchval("SELECT 1 FROM moegal_deleted_workspaces WHERE id=$1 AND owner_id=$2", key, owner):
                return False
            raise WorkspaceError(404, "项目不存在。")

    async def finish_removal(self, owner: str, workspace_id: UUID):
        await WorkspaceFiles(self.client, owner, workspace_id).request("DELETE")
        await self.pool.execute("DELETE FROM workspaces WHERE id=$1 AND owner_id=$2 AND state='removing'",
                                str(workspace_id), owner)

    async def open(self, owner: str, workspace_id: UUID) -> WorkspaceFiles:
        row = await self.pool.fetchval("SELECT 1 FROM workspaces WHERE id=$1 AND owner_id=$2 AND state='active'",
                                       str(workspace_id), owner)
        if not row:
            raise WorkspaceError(404, "项目不存在。")
        return WorkspaceFiles(self.client, owner, workspace_id)
