from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from uuid import UUID, uuid4, uuid5

import asyncpg
import httpx
from pydantic import BaseModel

from filesystem_service.contracts import WorkspaceError
from ..environment import ExecutionEnvironment, selected_environment
from .client import WorkspaceFiles, workspace_client
from .local import LocalClient


class Workspace(BaseModel):
    id: UUID
    name: str
    created_at: datetime
    execution_environment: ExecutionEnvironment


async def register_session_directory(
    db: asyncpg.Connection,
    owner: str,
    session: str,
    environment: ExecutionEnvironment,
) -> None:
    """在已持有会话事务锁时登记附件、命令、任务和文件工具使用的目录。

    Args:
        db: 已检查会话未删除的数据库连接。
        owner: 所属账号。
        session: 普通聊天 ID。
        environment: 此次操作实际使用的位置。
    """
    await db.execute(
        """INSERT INTO moegal_session_upload_dirs(owner,session_id,execution_environment)
           VALUES($1,$2,$3) ON CONFLICT DO NOTHING""", owner, session, environment,
    )


class Workspaces:
    """管理项目和普通聊天的归属、执行位置与文件客户端。

    Args:
        pool: 保存项目位置和生命周期的 Harness 数据库。
        client: 云端文件服务。
        local_client: 本机文件协议适配器，非 Windows 部署可不提供。
        fixed_environment: 独立实例的固定执行位置。旧部署按账号偏好选择。
    """

    def __init__(
        self,
        pool: asyncpg.Pool,
        client: httpx.AsyncClient | None,
        *,
        local_client: httpx.AsyncClient | None = None,
        fixed_environment: ExecutionEnvironment | None = None,
    ) -> None:
        self.pool = pool
        self.client = client
        self.local_client = local_client
        self.fixed_environment = fixed_environment

    def check_environment(self, environment: ExecutionEnvironment) -> None:
        """拒绝与当前实例不匹配的客户端请求或历史快照。"""
        if self.fixed_environment and environment != self.fixed_environment:
            raise WorkspaceError(409, "位置与当前服务不一致，请在对应位置新建聊天或项目。")

    async def environment(self, owner: str) -> ExecutionEnvironment:
        """独立实例不读取账号的旧版环境偏好。"""
        return self.fixed_environment or await selected_environment(self.pool, owner)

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
        environment = execution_environment or await self.environment(owner)
        self.check_environment(environment)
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

    async def for_task(
        self,
        owner: str,
        session: str,
        project: str | None,
        environment: ExecutionEnvironment,
    ) -> WorkspaceFiles:
        """按持久化任务的归属和位置打开工作区，不读取当前账号偏好。

        Args:
            owner: 提交任务的账号。
            session: 普通聊天的工作区编号。
            project: 项目聊天绑定的项目编号。
            environment: 原任务执行位置。
        """
        if project:
            files = await self.open(owner, UUID(project))
            if files.execution_environment != environment:
                raise WorkspaceError(409, "任务执行环境与项目位置不一致。")
            return files
        return self.session_files(owner, session, environment)

    async def local_task(
        self,
        owner: str,
        session: str,
        project: str | None,
    ) -> tuple[WorkspaceFiles, Path]:
        """为 PowerShell 或 MCP 服务准备同一个已鉴权的 Windows 工作目录。

        Args:
            owner: 提交任务的账号。
            session: 提交时的会话编号。
            project: 项目聊天的项目编号，普通聊天为空。
        """
        files = await self.for_task(owner, session, project, "windows")
        if not isinstance(files.client, LocalClient):
            raise WorkspaceError(503, "本机工作区不可用。")
        await files.prepare_session()
        directory = await files.client.directory(files.kind, UUID(owner), files.workspace_id)
        return files, directory

    def session_files(
        self,
        owner: str,
        session: str,
        environment: ExecutionEnvironment,
    ) -> WorkspaceFiles:
        """为已鉴权或正在首次接纳的普通聊天绑定本轮位置，纯聊天不创建目录。

        Args:
            owner: 会话所有者。
            session: 普通聊天 ID，不能用来创建项目绑定。
            environment: 提交时的执行环境，恢复旧任务时沿用原选择。
        """
        self.check_environment(environment)
        client = self.local_client if environment == "windows" else self.client
        return WorkspaceFiles(
            client, owner, UUID(session), environment, kind="session",
            register=partial(self.track_session, owner, session, environment),
        )

    async def track_session(self, owner: str, session: str, environment: ExecutionEnvironment) -> None:
        """先登记清理位置，再允许工具或命令创建目录，避免删除后重新写入。

        Args:
            owner: 账号 ID。
            session: 普通聊天 ID。
            environment: 即将产生文件的执行环境。
        """
        async with self.pool.acquire() as db, db.transaction():
            await db.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 1))", session)
            if await db.fetchval("SELECT 1 FROM moegal_deleted_sessions WHERE session_id=$1", session):
                raise WorkspaceError(410, "聊天已删除。")
            await register_session_directory(db, owner, session, environment)

    async def discard_unbound_session(self, owner: str, session: str) -> None:
        """同步首轮失败时回收没有会话记录、也没有后续任务接管的目录。

        Args:
            owner: 首次发起请求的账号。
            session: 服务端为本次同步请求分配的会话 ID。
        """
        async with self.pool.acquire() as db, db.transaction():
            await db.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 1))", session)
            # save_reply 可能已提交。已提交的后台任务也会由 poll_jobs 恢复为可见会话。
            pending = await db.fetchval("""
                WITH dirs AS (
                    DELETE FROM moegal_session_upload_dirs WHERE owner=$1 AND session_id=$2
                        AND NOT EXISTS (SELECT 1 FROM moegal_conv_records WHERE conversation_id=$2)
                        AND NOT EXISTS (SELECT 1 FROM moegal_jobs WHERE owner=$1 AND session_id=$2 AND NOT discarded)
                    RETURNING owner,session_id,execution_environment
                )
                INSERT INTO moegal_upload_cleanup(owner,session_id,execution_environment)
                    SELECT * FROM dirs ON CONFLICT DO NOTHING RETURNING true
            """, owner, session)
        if pending:
            await self.cleanup_session(owner, session)

    async def cleanup_session(self, owner: str, session: str) -> None:
        """只清理已登记的普通聊天目录。两端独立确认，单端离线时保留其待办。

        Args:
            owner: 已删除会话的账号。
            session: 会话 ID，不能用于删除项目目录。
        """
        rows = await self.pool.fetch(
            "SELECT execution_environment FROM moegal_upload_cleanup WHERE owner=$1 AND session_id=$2",
            owner, session,
        )
        failure = None
        for row in rows:
            environment = row["execution_environment"]
            files = self.session_files(owner, session, environment)
            try:
                await files.request("DELETE", timeout=None if environment == "windows" else 120)
            except WorkspaceError as exc:
                failure = exc
                continue
            await self.pool.execute(
                "DELETE FROM moegal_upload_cleanup WHERE owner=$1 AND session_id=$2 AND execution_environment=$3",
                owner, session, environment,
            )
        if failure:
            raise failure

    async def recover_sessions(self) -> None:
        """重试仍有后台挂载或文件服务暂时离线的清理请求。"""
        for row in await self.pool.fetch("SELECT DISTINCT owner,session_id FROM moegal_upload_cleanup"):
            try:
                await self.cleanup_session(row["owner"], row["session_id"])
            except WorkspaceError:
                continue

    async def _files(self, owner: str, workspace_id: UUID, states: tuple[str, ...]) -> WorkspaceFiles:
        environment = await self.pool.fetchval(
            """SELECT execution_environment FROM workspaces
               WHERE id=$1 AND owner_id=$2 AND state=ANY($3::text[])""",
            str(workspace_id), owner, states,
        )
        if not environment:
            raise WorkspaceError(404, "项目不存在。")
        self.check_environment(environment)
        client = workspace_client(environment, self.client, self.local_client)
        return WorkspaceFiles(client, owner, workspace_id, environment)
