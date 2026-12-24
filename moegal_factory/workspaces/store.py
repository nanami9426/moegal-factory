from datetime import UTC, datetime
from uuid import UUID, uuid4, uuid5

import asyncpg
import httpx
from pydantic import BaseModel

from filesystem_service.contracts import WorkspaceError
from ..environment import ExecutionEnvironment, selected_environment
from .client import WorkspaceFiles, workspace_client


class Workspace(BaseModel):
    id: UUID
    name: str
    created_at: datetime
    execution_environment: ExecutionEnvironment


class Workspaces:
    """统一管理项目的归属、执行位置与文件客户端。

    Args:
        pool: 保存项目位置和生命周期的 Harness 数据库。
        client: 云端文件服务。
        local_client: 本机文件协议适配器，非 Windows 部署可不提供。
    """

    def __init__(
        self,
        pool: asyncpg.Pool,
        client: httpx.AsyncClient | None,
        *,
        local_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.pool = pool
        self.client = client
        self.local_client = local_client

    async def list(self, owner: str) -> list[Workspace]:
        rows = await self.pool.fetch("""SELECT id,name,created_at,execution_environment FROM workspaces
                                     WHERE owner_id=$1 AND state='active' ORDER BY created_at DESC""", owner)
        return [Workspace(**row) for row in rows]

    async def create(
        self,
        owner: str,
        name: str,
        request_id: UUID | None = None,
        *,
        execution_environment: ExecutionEnvironment | None = None,
    ) -> Workspace:
        """首次创建时确定位置，重试和服务重启都沿用原位置。

        Args:
            owner: 登录账号 ID。
            name: 已校验的项目名称。
            request_id: 用户端生成的幂等键。
            execution_environment: 创建时选择的位置，省略时采用账号偏好。
        """
        key = str(uuid5(UUID(owner), str(request_id)) if request_id else uuid4())
        environment = execution_environment or await selected_environment(self.pool, owner)
        async with self.pool.acquire() as db, db.transaction():
            await db.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 2))", key)
            if await db.fetchval("SELECT 1 FROM moegal_deleted_workspaces WHERE id=$1", key):
                raise WorkspaceError(410, "项目已删除。")
            await db.execute("""INSERT INTO workspaces(id,owner_id,name,created_at,state,execution_environment)
                VALUES ($1,$2,$3,$4,'creating',$5) ON CONFLICT (id) DO NOTHING""",
                key, owner, name, datetime.now(UTC), environment)
            row = await db.fetchrow("SELECT * FROM workspaces WHERE id=$1 AND owner_id=$2", key, owner)
            if row is None or row["name"] != name:
                raise WorkspaceError(409, "项目创建请求冲突。")
            if execution_environment is not None and row["execution_environment"] != execution_environment:
                raise WorkspaceError(409, "同一创建请求不能更改项目位置。")
            # 本机适配器缺失时回滚，不留下无法打开的半成品项目。
            workspace_client(row["execution_environment"], self.client, self.local_client)
        if row["state"] == "removing":
            raise WorkspaceError(410, "项目已删除。")
        item = Workspace(**row)
        if row["state"] == "creating":
            await self.finish_creation(owner, item.id)
        return item

    async def finish_creation(self, owner: str, workspace_id: UUID) -> None:
        files = await self._files(owner, workspace_id, ("creating", "active"))
        await files.request("PUT")
        active = await self.pool.fetchval("""UPDATE workspaces SET state='active'
            WHERE id=$1 AND owner_id=$2 AND state IN ('creating','active') RETURNING id""", str(workspace_id), owner)
        if not active:
            raise WorkspaceError(410, "项目已删除。")

    async def begin_removal(self, owner: str, workspace_id: UUID) -> WorkspaceFiles | None:
        """锁定删除目标，返回后续清理使用的文件客户端。重复删除已完成的项目返回 None。

        Args:
            owner: 登录账号 ID。
            workspace_id: 待删除的项目编号。
        """
        key = str(workspace_id)
        async with self.pool.acquire() as db, db.transaction():
            await db.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 2))", key)
            environment = await db.fetchval(
                "UPDATE workspaces SET state='removing' WHERE id=$1 AND owner_id=$2 RETURNING execution_environment",
                key, owner,
            )
            if environment:
                client = workspace_client(environment, self.client, self.local_client)
                await db.execute("UPDATE moegal_uploads SET state='deleting' WHERE owner=$1 AND kind='project' AND scope=$2", owner, key)
                await db.execute("INSERT INTO moegal_deleted_workspaces VALUES ($1,$2) ON CONFLICT DO NOTHING", key, owner)
                return WorkspaceFiles(client, owner, workspace_id, environment)
            if await db.fetchval("SELECT 1 FROM moegal_deleted_workspaces WHERE id=$1 AND owner_id=$2", key, owner):
                return None
            raise WorkspaceError(404, "项目不存在。")

    async def finish_removal(self, files: WorkspaceFiles) -> None:
        """使用开始删除时确认的位置清理文件和项目记录。

        Args:
            files: 由 begin_removal 确认归属和位置的文件客户端。
        """
        # 启动恢复与用户重试可能同时完成。两步删除都可重放，不依赖另一方尚未删除的项目行。
        await files.request("DELETE")
        await self.pool.execute("DELETE FROM workspaces WHERE id=$1 AND owner_id=$2 AND state='removing'",
                                str(files.workspace_id), files.owner)

    async def open(self, owner: str, workspace_id: UUID) -> WorkspaceFiles:
        return await self._files(owner, workspace_id, ("active",))

    async def prepare_windows_command(self, owner: str, session: str, project: str | None) -> None:
        """执行前确认本机项目归属，普通聊天即使没上传文件也登记待清理目录。

        Args:
            owner: 当前账号 ID。
            session: 提交命令的聊天 ID。
            project: 会话绑定的项目 ID，普通聊天为 None。
        """
        if project:
            files = await self.open(owner, UUID(project))
            if files.execution_environment != "windows":
                raise WorkspaceError(409, "云端项目不能运行本机命令。")
            return
        async with self.pool.acquire() as db, db.transaction():
            await db.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 1))", session)
            if await db.fetchval("SELECT 1 FROM moegal_deleted_sessions WHERE session_id=$1", session):
                raise WorkspaceError(410, "聊天已删除。")
            await db.execute(
                """INSERT INTO moegal_session_upload_dirs(owner,session_id,execution_environment)
                   VALUES($1,$2,'windows') ON CONFLICT DO NOTHING""", owner, session,
            )

    async def _files(self, owner: str, workspace_id: UUID, states: tuple[str, ...]) -> WorkspaceFiles:
        environment = await self.pool.fetchval(
            """SELECT execution_environment FROM workspaces
               WHERE id=$1 AND owner_id=$2 AND state=ANY($3::text[])""",
            str(workspace_id), owner, states,
        )
        if not environment:
            raise WorkspaceError(404, "项目不存在。")
        client = workspace_client(environment, self.client, self.local_client)
        return WorkspaceFiles(client, owner, workspace_id, environment)
