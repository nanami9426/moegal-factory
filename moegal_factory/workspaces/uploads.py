"""上传原件的账号、配额和生命周期。磁盘发布与删除均可在中断后重放。"""
import asyncio
import hashlib
import json
from collections.abc import AsyncIterable, AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import PurePath
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4
from weakref import WeakValueDictionary

import httpx
from pydantic import BaseModel, Field

from filesystem_service.contracts import FileOperation, Kind, WorkspaceError
from filesystem_service.uploads import MAX_UPLOAD, SCOPE_LIMIT, upload_name
from filesystem_service.images import MAX_SOURCE_BYTES, MAX_TURN_IMAGES, inspect_image
from ..storage import Executor
from ..storage.sql import SQLITE, lock_resource, sql
from ..environment import ExecutionEnvironment
from .client import WorkspaceFiles, workspace_client
from .local import LocalClient
from .store import Workspaces, register_session_directory

if TYPE_CHECKING:
    from ..chat.store import ChatStore


class UploadRef(BaseModel):
    id: str
    name: str
    size: int
    execution_environment: ExecutionEnvironment = "sandbox"
    deleted: bool = False
    media_type: str | None = Field(default=None, exclude_if=lambda v: v is None)
    width: int | None = Field(default=None, exclude_if=lambda v: v is None)
    height: int | None = Field(default=None, exclude_if=lambda v: v is None)
    image_error: str | None = Field(default=None, exclude_if=lambda v: v is None)
    image_index: int | None = Field(default=None, exclude_if=lambda v: v is None)


def upload_ref(row, **updates) -> UploadRef:
    image = row["image_info"] or {}
    return UploadRef(**{**dict(row), **(json.loads(image) if isinstance(image, str) else image), **updates})


def numbered_images(refs: list[UploadRef], supports_images: bool) -> list[UploadRef]:
    """按消息内的附件顺序编号，并在绑定原件前检查模型能力。"""
    number = 0
    result = []
    for ref in refs:
        if ref.image_error:
            raise WorkspaceError(422, f"{ref.name}：{ref.image_error}")
        if ref.media_type and not ref.deleted:
            if not supports_images:
                raise WorkspaceError(422, "当前模型不支持图片输入，请切换到视觉模型。")
            number += 1
            if number > MAX_TURN_IMAGES:
                raise WorkspaceError(422, f"每条消息最多发送 {MAX_TURN_IMAGES} 张图片。")
            ref = ref.model_copy(update={"image_index": number})
        result.append(ref)
    return result


async def read_image_bytes(response: httpx.Response) -> bytes:
    """从网关读取有界的图片原件，并始终释放响应流。"""
    data = bytearray()
    try:
        async for chunk in response.aiter_bytes():
            if len(data) + len(chunk) > MAX_SOURCE_BYTES:
                raise WorkspaceError(413, "图片原件超过 32 MiB。")
            data.extend(chunk)
        return bytes(data)
    except httpx.RequestError:
        raise WorkspaceError(503, "暂时无法读取图片原件。") from None
    finally:
        await response.aclose()


@dataclass(frozen=True)
class UploadScope:
    """已鉴权的上传目录。两端使用相同的相对 URL，文件客户端由环境决定。

    Args:
        owner: 账号 ID。
        kind: project 表示项目，session 表示普通聊天。
        key: 项目或会话 ID。
        execution_environment: 上传所属的工作区，旧记录沿用云端沙箱。
    """

    owner: str
    kind: Kind
    key: str
    execution_environment: ExecutionEnvironment = "sandbox"

    @property
    def url(self) -> str:
        return f"/uploads/{self.kind}/{self.owner}/{self.key}"


class Uploads:
    """按上传时的执行环境管理原件、草稿和清理记录。

    Args:
        workspaces: 项目和普通聊天共用的工作区管理器，提供数据库和两端文件客户端。
    """

    def __init__(self, workspaces: Workspaces) -> None:
        self.pool = workspaces.pool
        self.workspaces = workspaces
        # 单个 Harness 协调上传和恢复。超长本机传输仍在进行时不能按遗留草稿回收。
        self._receiving: set[str] = set()
        self._item_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    @asynccontextmanager
    async def _original(self, item: UUID | str) -> AsyncIterator[Executor]:
        """保护原件从 ID 校验到文件打开、复制或清理的全过程。

        Args:
            item: 原件或暂存文件的唯一标识。
        """
        if sql(self.pool) is SQLITE:
            # 本机只有一个调度进程。按文件互斥，复制大文件时允许其他会话继续写数据库。
            async with self._item_locks.setdefault(str(item), asyncio.Lock()):
                yield self.pool
        else:
            async with self.pool.acquire() as db, db.transaction():
                yield db

    async def request(
        self,
        method: str,
        path: str,
        *,
        environment: ExecutionEnvironment,
        stream: bool = False,
        **kwargs: Any,
    ) -> httpx.Response:
        client = workspace_client(environment, self.workspaces.client, self.workspaces.local_client)
        try:
            timeout = None if environment == "windows" else 120
            req = client.build_request(method, path, timeout=timeout, **kwargs)
            response = await client.send(req, stream=stream)
        except httpx.RequestError:
            raise WorkspaceError(503, "文件服务暂时不可用。") from None
        if not response.is_success and not (stream and response.status_code == 416):
            try:
                await response.aread()
                try:
                    message = response.json()["detail"]
                except (KeyError, ValueError):
                    message = "文件服务暂时不可用。"
                raise WorkspaceError(response.status_code, str(message))
            finally:
                await response.aclose()
        return response

    async def stage(
        self,
        owner: str,
        name: str,
        size: int,
        chunks: AsyncIterable[bytes],
        *,
        request_key: UUID | None = None,
        scope: UploadScope | None = None,
        environment: ExecutionEnvironment | None = None,
        expected_environment: ExecutionEnvironment | None = None,
    ) -> UploadRef:
        """确定存储位置后预留空间，再把字节写到对应的文件服务。

        Args:
            owner: 登录账号 ID。
            name: 用户看到的文件名。
            size: 申报的字节数，网关独立核对。
            chunks: 上传请求的异步字节流。
            request_key: 客户端为同一次上传重试复用的 UUID。
            scope: 面板的最终目录，输入框草稿为空。
            environment: 项目草稿使用项目位置，普通聊天草稿从账号偏好读取。
            expected_environment: 页面显示的预期位置，仅校验，不参与路由。
        """
        name = upload_name(name)
        if scope is not None:
            environment = scope.execution_environment
        if environment is None:
            environment = await self.workspaces.environment(owner)
        self.workspaces.check_environment(environment)
        if expected_environment is not None and expected_environment != environment:
            raise WorkspaceError(409, "上传位置已改变，请确认执行环境后重新上传。")
        cloud = environment == "sandbox"
        if cloud and not 0 <= size <= MAX_UPLOAD:
            raise WorkspaceError(413, "单文件上限为 32 MiB。")
        # 原件长度按 PostgreSQL bigint 记录。两端仍会核对实际收到的字节数。
        if size < 0 or size > 2**63 - 1:
            raise WorkspaceError(422, "上传文件大小无效。")
        timeout = 600 if cloud else None
        # 在创建接收记录前确认文件接口已装配，避免生成无人能清理的临时记录。
        workspace_client(environment, self.workspaces.client, self.workspaces.local_client)
        item = str(uuid4())
        intent = scope.url if scope else "draft"
        retry_key = str(request_key) if request_key else None
        async with self.pool.acquire() as db, db.transaction():
            await lock_resource(db, owner, "uploads")
            previous = None
            if retry_key:
                previous = await db.fetchrow(
                    "SELECT * FROM moegal_uploads WHERE owner=$1 AND request_key=$2", owner, retry_key,
                )
            if not previous and cloud:
                used = await db.fetchval(
                    """SELECT coalesce(sum(size),0) FROM moegal_uploads
                       WHERE owner=$1 AND execution_environment=$2 AND kind IS NULL""", owner, environment,
                )
                if used + size > SCOPE_LIMIT:
                    raise WorkspaceError(413, "草稿上传空间已满。")
            if not previous:
                await db.execute(
                    """INSERT INTO moegal_uploads(
                           id,owner,name,size,state,original_name,request_key,intent,execution_environment
                       ) VALUES($1,$2,$3,$4,'receiving',$3,$5,$6,$7)""",
                    item, owner, name, size, retry_key, intent, environment,
                )
        if previous:
            if previous["execution_environment"] != environment:
                raise WorkspaceError(409, "上传位置已改变，请在当前环境重新上传。")
            if (previous["original_name"], previous["size"], previous["intent"]) != (name, size, intent):
                raise WorkspaceError(409, "同一上传请求的文件或目录已改变。")
            if previous["state"] not in ("draft", "publishing", "ready"):
                raise WorkspaceError(409, "上一份上传正在处理，请稍后重试。")
            digest = hashlib.sha256()
            received = 0
            async with asyncio.timeout(timeout):
                async for chunk in chunks:
                    received += len(chunk)
                    if received > size:
                        raise WorkspaceError(413, "文件超过申报大小。")
                    digest.update(chunk)
            if digest.hexdigest() != previous["digest"] or received != size:
                raise WorkspaceError(409, "重试上传的文件内容已改变。")
            return upload_ref(previous)
        self._receiving.add(item)
        try:
            async with asyncio.timeout(timeout):
                response = await self.request(
                    "PUT", f"/staging/{owner}/{item}", environment=environment,
                    params={"size": size}, content=chunks,
                )
            data = response.json()
            image = data.get("image", {})
            await self.pool.execute(
                """UPDATE moegal_uploads SET state='draft',digest=$2,image_info=$3,
                   created=CASE WHEN execution_environment='windows' THEN now() ELSE created END WHERE id=$1""",
                item, data["digest"], json.dumps(image),
            )
        except BaseException:
            await self.pool.execute("UPDATE moegal_uploads SET state='deleting' WHERE id=$1", item)
            try:
                await self.sync(item)
            except WorkspaceError:
                pass
            raise
        finally:
            self._receiving.discard(item)
        return UploadRef(id=item, name=name, size=size, execution_environment=environment, **image)

    @asynccontextmanager
    async def admission(
        self,
        scope: UploadScope,
        ids: Sequence[str | UUID],
        store: "ChatStore | None" = None,
        *,
        new_session: bool = False,
        supports_images: bool | None = None,
    ) -> AsyncIterator[tuple[list[UploadRef], "ChatStore | None"]]:
        """在同一数据库事务内绑定草稿和保存接收它的消息；磁盘发布可重试。

        Args:
            scope: 从已鉴权项目或会话推导的目录。
            ids: 按用户选择顺序排列的附件 ID。
            store: 当前聊天存储；面板直接发布时为空。
            new_session: 允许在本事务内创建尚不存在的普通会话。
            supports_images: 聊天模型的视觉能力；文件面板不限制图片。
        """
        if not ids:
            yield [], store
            return
        environment = scope.execution_environment
        async with self.pool.acquire() as db, db.transaction():
            await lock_resource(db, scope.key, "uploads")
            if scope.kind == "project":
                if not await db.fetchval(
                    f"""SELECT 1 FROM workspaces WHERE id=$1 AND owner_id=$2
                       AND execution_environment=$3 AND state='active'{sql(db).share}""",
                    scope.key, scope.owner, environment,
                ):
                    raise WorkspaceError(404, "项目不存在。")
            else:
                await lock_resource(db, scope.key, "session")
                if await db.fetchval("SELECT 1 FROM moegal_deleted_sessions WHERE session_id=$1", scope.key):
                    raise WorkspaceError(410, "聊天已删除。")
                if not new_session and not await db.fetchval(f"SELECT 1 FROM {sql(db).records} WHERE conversation_id=$1 AND scope=$2",
                                                             scope.key, scope.owner):
                    raise WorkspaceError(404, "会话不存在。")
            names = await db.fetch(
                """SELECT name,size FROM moegal_uploads
                   WHERE owner=$1 AND kind=$2 AND scope=$3 AND execution_environment=$4""",
                scope.owner, scope.kind, scope.key, environment,
            )
            taken = {row["name"].casefold() for row in names}
            used = sum(row["size"] for row in names)
            refs = []
            newly_bound = []
            rows = await db.fetch(
                f"""SELECT * FROM moegal_uploads WHERE owner=$1 AND id {sql(db).contains(2)}
                    AND (state<>'draft' OR created > {sql(db).ago(24)}) ORDER BY id{sql(db).update}""",
                scope.owner, [str(item) for item in ids],
            )
            by_id = {row["id"]: row for row in rows}
            for item in ids:
                row = by_id.get(str(item))
                if row is None or row["state"] not in ("draft", "publishing", "ready"):
                    raise WorkspaceError(422, "附件已删除或过期，请重新选择。")
                if row["kind"] is not None:
                    if (row["kind"], row["scope"]) != (scope.kind, scope.key):
                        raise WorkspaceError(404, "附件不在本聊天的文件目录中。")
                if row["execution_environment"] != environment:
                    raise WorkspaceError(422, "附件与当前工作区的执行环境不同，请在当前环境重新上传。")
                if row["image_info"] is None and row["size"] <= MAX_SOURCE_BYTES:
                    # 老附件尚未记录格式；持行锁读取，避免同名重传改变原件。
                    response = None
                    if row["state"] in ("draft", "publishing"):
                        try:
                            response = await self.request(
                                "GET", f"/staging/{scope.owner}/{item}", environment=environment, stream=True,
                            )
                        except WorkspaceError as exc:
                            if row["state"] != "publishing" or exc.status != 404:
                                raise
                    if response is None:
                        params = {"name": row["name"]}
                        if environment == "windows":
                            # 本机程序可能在上传之后改写原件，读取时再次限制图片字节数。
                            params["image"] = "true"
                        response = await self.request(
                            "GET", scope.url + "/file", environment=environment, params=params, stream=True,
                        )
                    image = await asyncio.to_thread(
                        inspect_image, await read_image_bytes(response), oversized_as_file=environment == "windows",
                    )
                    await db.execute("UPDATE moegal_uploads SET image_info=$2 WHERE id=$1", row["id"], json.dumps(image))
                    row = {**dict(row), "image_info": json.dumps(image)}
                if row["kind"] is not None:
                    refs.append(upload_ref(row))
                    continue
                used += row["size"]
                if environment == "sandbox" and used > SCOPE_LIMIT:
                    raise WorkspaceError(413, "上传目录已达到 256 MiB 上限。")
                path = PurePath(row["name"])
                name = path.name
                number = 1
                while name.casefold() in taken:
                    number += 1
                    suffix = f" ({number}){path.suffix}"
                    budget = 240 - len(suffix.encode("utf-8"))
                    if budget < 1:
                        suffix = f" ({number})"
                        budget = 240 - len(suffix)
                    stem = path.stem.encode("utf-8")[:budget].decode("utf-8", errors="ignore")
                    name = stem + suffix
                taken.add(name.casefold())
                newly_bound.append((row["id"], name))
                await db.execute("UPDATE moegal_uploads SET kind=$2,scope=$3,name=$4,state='publishing' WHERE id=$1",
                                 row["id"], scope.kind, scope.key, name)
                refs.append(upload_ref(row, name=name))
            if supports_images is not None:
                refs = numbered_images(refs, supports_images)
            try:
                for item, name in newly_bound:
                    # 本机程序也能写入 user_upload，先检查磁盘上的同名文件，再接纳这条消息。
                    await self.request(
                        "PUT", f"{scope.url}/{item}/reservation", environment=environment,
                        params={"name": name} if environment == "windows" else None,
                    )
                if scope.kind == "session" and newly_bound:
                    await register_session_directory(db, scope.owner, scope.key, environment)
                yield refs, store.bind(db) if store else None
            except BaseException:
                for item, _ in newly_bound:
                    try:
                        await self.request("DELETE", f"/staging/{scope.owner}/{item}/reservation", environment=environment)
                    except WorkspaceError:
                        pass  # 文件网关恢复后，草稿过期清理仍能通过磁盘日志释放空间。
                raise

    async def sync(self, item: UUID | str) -> None:
        """持原件锁完成发布或删除，避免同名重传与旧文件清理交错。

        Args:
            item: 上传原件的稳定 ID。
        """
        async with self._original(item) as db:
            row = await db.fetchrow(f"SELECT * FROM moegal_uploads WHERE id=$1{sql(db).update}", str(item))
            if not row or row["state"] not in ("publishing", "deleting"):
                return
            environment = row["execution_environment"]
            draft = f"/staging/{row['owner']}/{item}"
            if row["kind"]:
                scope = UploadScope(row["owner"], row["kind"], row["scope"], environment)
                params = {"name": row["name"]}
                if row["state"] == "publishing":
                    await self.request("PUT", f"{scope.url}/{item}", environment=environment, params=params)
                else:
                    # 本地仍有草稿时发布尚未完成，不能误删此时出现的同名工作文件。
                    if environment == "windows":
                        params["item"] = str(item)
                    await self.request("DELETE", scope.url + "/file", environment=environment, params=params)
            await self.request("DELETE", draft, environment=environment)
            if row["state"] == "deleting":
                await db.execute("DELETE FROM moegal_uploads WHERE id=$1", str(item))
            else:
                # 发布文件期间项目或聊天可能被删除，不可覆盖已经登记的清理状态。
                await db.execute(
                    "UPDATE moegal_uploads SET state='ready' WHERE id=$1 AND state='publishing'", str(item),
                )

    async def available_ids(self, owner: str, ids: set[str]) -> set[str]:
        """批量核对会话中仍可访问的附件 ID。"""
        rows = await self.pool.fetch(
            f"""SELECT id FROM moegal_uploads WHERE owner=$1 AND id {sql(self.pool).contains(2)}
                AND state IN ('ready','publishing')""", owner, list(ids),
        )
        return {row["id"] for row in rows}

    async def missing_images(
        self,
        scope: UploadScope,
        session: str,
        uploads: set[str],
        snapshots: set[str],
    ) -> set[str]:
        """只核对占位图片的归属与可用性，不为已卸载图片读取像素。

        Args:
            scope: 当前账号已获授权的附件范围。
            session: 工作区快照所属的会话。
            uploads: 要核对的附件 ID。
            snapshots: 要核对的快照 ID。
        """
        tables = sql(self.pool)
        missing = set()
        if uploads:
            rows = await self.pool.fetch(
                f"""SELECT id FROM moegal_uploads WHERE owner=$1 AND kind=$2 AND scope=$3
                    AND id {tables.contains(4)} AND state IN ('ready','publishing')""",
                scope.owner, scope.kind, scope.key, list(uploads),
            )
            missing.update(uploads.difference(row["id"] for row in rows))
        if snapshots:
            rows = await self.pool.fetch(
                f"""SELECT id FROM moegal_image_snapshots WHERE owner=$1 AND session_id=$2
                    AND id {tables.contains(3)}""",
                scope.owner, session, list(snapshots),
            )
            missing.update(snapshots.difference(row["id"] for row in rows))
        return missing

    async def abandon_draft(self, item: str) -> None:
        """直接上传失败时标记尚未绑定的暂存文件，留给恢复任务清理。"""
        await self.pool.execute(
            "UPDATE moegal_uploads SET state='deleting' WHERE id=$1 AND state='draft' AND kind IS NULL", item,
        )

    async def has_files(self, scope: UploadScope) -> bool:
        return await self.pool.fetchval(
            """SELECT EXISTS(SELECT 1 FROM moegal_uploads
               WHERE owner=$1 AND kind=$2 AND scope=$3 AND execution_environment=$4
               AND state IN ('ready','publishing'))""",
            scope.owner, scope.kind, scope.key, scope.execution_environment,
        )

    async def list(self, scope: UploadScope, *, include_history: bool = False) -> list[UploadRef]:
        """列出当前工作区原件，核对会话历史时可包含其他环境的图片引用。

        Args:
            scope: 已鉴权的项目或会话。
            include_history: 仅普通聊天的历史引用允许按 ID 跨环境回看。
        """
        rows = await self.pool.fetch(
            """SELECT * FROM moegal_uploads WHERE owner=$1 AND kind=$2 AND scope=$3
               AND (execution_environment=$4 OR $5) AND state IN ('ready','publishing') ORDER BY created,id""",
            scope.owner, scope.kind, scope.key, scope.execution_environment,
            include_history and scope.kind == "session",
        )
        return [upload_ref(row) for row in rows]

    async def draft_bytes(self, owner: str, item: UUID) -> bytes:
        async with self._original(item) as db:
            row = await db.fetchrow(
                f"""SELECT execution_environment,size FROM moegal_uploads WHERE owner=$1 AND id=$2
                   AND state='draft' AND created > {sql(db).ago(24)}{sql(db).share}""",
                owner, str(item),
            )
            if not row:
                raise WorkspaceError(404, "草稿已删除或过期。")
            if row["size"] > MAX_SOURCE_BYTES:
                raise WorkspaceError(413, "图片原件超过 32 MiB。")
            response = await self.request(
                "GET", f"/staging/{owner}/{item}", environment=row["execution_environment"], stream=True,
            )
            return await read_image_bytes(response)

    async def image_bytes(self, scope: UploadScope, item: UUID) -> tuple[str, bytes]:
        """按附件 ID 回看历史图片，相同会话切换环境后仍从原位置读取。

        Args:
            scope: 已鉴权的项目或会话。
            item: 对应的图片附件 ID。
        """
        row = await self.pool.fetchrow(
            """SELECT digest,size FROM moegal_uploads WHERE owner=$1 AND kind=$2
               AND scope=$3 AND id=$4 AND state IN ('ready','publishing')""",
            scope.owner, scope.kind, scope.key, str(item),
        )
        if not row:
            raise WorkspaceError(404, "文件已删除或不可访问。")
        if row["size"] > MAX_SOURCE_BYTES:
            raise WorkspaceError(413, "图片原件超过 32 MiB。")
        name, response = await self.resource(scope, item, "file", include_history=True)
        data = await read_image_bytes(response)
        if row["digest"] and hashlib.sha256(data).hexdigest() != row["digest"]:
            raise WorkspaceError(415, "图片原件内容已改变，无法校验。")
        return name, data

    async def copy_original(self, files: WorkspaceFiles, item: UUID, operation: FileOperation) -> None:
        """在当前工作区内复制原件。核对 ID、位置与文件名，避免旧 ID 读到同名新文件。

        Args:
            files: 已鉴权的工作区。
            item: 当前账号上传的原件 ID。
            operation: 指定 user_upload/ 原件和普通目标的复制操作。
        """
        if operation.action != "copy":
            raise WorkspaceError(403, "只能将上传原件复制到普通目录。")
        async with self._original(item) as db:
            name = await db.fetchval(f"""
                SELECT name FROM moegal_uploads WHERE owner=$1 AND id=$2 AND kind=$3 AND scope=$4
                    AND execution_environment=$5 AND state='ready'{sql(db).share}
            """, files.owner, str(item), files.kind, str(files.workspace_id), files.execution_environment)
            if name is None or operation.path != "user_upload/" + name:
                raise WorkspaceError(404, "当前工作区中没有该上传原件。")
            await files.operate(operation, original=True)

    async def resource(
        self,
        scope: UploadScope,
        item: UUID | str,
        operation: str,
        *,
        offset: int = 0,
        include_history: bool = False,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        preview: bool = False,
    ) -> tuple[str, httpx.Response]:
        """校验归属并打开原件，保持文件引用与本次读取一致。

        Args:
            scope: 已鉴权的项目或会话。
            item: 上传原件的稳定 ID。
            operation: file 下载字节，text 读取 UTF-8 片段。
            offset: 读取文本时的起始字节位置。
            include_history: 下载及预览历史原件时允许访问同一普通聊天的另一环境。
            method: 原件下载使用 GET，查询响应头使用 HEAD。
            headers: 下载范围和续传条件。
            preview: 是否限制预览响应大小。
        """
        row = await self.pool.fetchrow("""SELECT * FROM moegal_uploads WHERE owner=$1 AND kind=$2 AND scope=$3
            AND id=$4 AND state IN ('ready','publishing')""", scope.owner, scope.kind, scope.key, str(item))
        # 表单下载和历史图片按原件 ID 定位。模型读取文本时仅允许访问本轮工作区。
        history = include_history and operation == "file" and scope.kind == "session"
        if not row or (not history and row["execution_environment"] != scope.execution_environment):
            raise WorkspaceError(404, "文件已删除或不可访问。")
        if row["state"] == "publishing":
            await self.sync(item)
        # 保持原件锁直到网关打开文件，防止删除加同名重传让旧 ID 指向新的字节。
        async with self._original(item) as db:
            if not await db.fetchval(f"SELECT 1 FROM moegal_uploads WHERE id=$1 AND state='ready'{sql(db).share}", str(item)):
                raise WorkspaceError(404, "文件已删除。")
            if (operation == "file" and row["execution_environment"] == "windows"
                    and isinstance(self.workspaces.local_client, LocalClient)):
                # ASGITransport 会在返回响应前收齐全部字节，本机下载直接打开受检句柄。
                response = await self.workspaces.local_client.download(
                    scope.kind, UUID(scope.owner), UUID(scope.key), row["name"],
                    method=method, headers=headers, preview=preview,
                )
                return row["name"], response
            params = {"name": row["name"]}
            if operation == "text":
                params["offset"] = offset
            if preview:
                params["preview"] = True
            response = await self.request(
                method, scope.url + "/" + operation, environment=row["execution_environment"],
                params=params, stream=operation == "file", **({"headers": headers} if headers else {}),
            )
            return row["name"], response

    async def delete(self, owner: str, item: UUID | str, scope: UploadScope | None = None) -> None:
        async with self.pool.acquire() as db, db.transaction():
            row = await db.fetchrow(f"SELECT * FROM moegal_uploads WHERE owner=$1 AND id=$2{sql(db).update}", owner, str(item))
            if not row or (row["kind"], row["scope"]) != ((scope.kind, scope.key) if scope else (None, None)):
                raise WorkspaceError(404, "文件不存在。")
            await db.execute("UPDATE moegal_uploads SET state='deleting' WHERE id=$1", str(item))
        await self.sync(item)

    async def recover(self) -> None:
        # 同步首轮若在保存会话前崩溃，清理没有会话记录的临时快照。
        dialect = sql(self.pool)
        await self.pool.execute(f"""DELETE FROM moegal_image_snapshots AS s WHERE s.created < {dialect.ago(24)}
            AND NOT EXISTS(SELECT 1 FROM {dialect.records} r WHERE r.conversation_id=s.session_id AND r.scope=s.owner)""")
        await self.pool.execute(f"""UPDATE moegal_uploads SET state='deleting' WHERE
            (state='draft' AND created < {dialect.ago(24)}) OR
            (state='receiving' AND created < {dialect.ago(1)} AND NOT (id {dialect.contains(1)})) OR
            (kind='project' AND EXISTS(SELECT 1 FROM moegal_deleted_workspaces WHERE id=scope))""",
            list(self._receiving),
        )
        rows = await self.pool.fetch("SELECT id FROM moegal_uploads WHERE state IN ('publishing','deleting') ORDER BY created")
        for row in rows:
            try:
                await self.sync(row["id"])
            except WorkspaceError:
                continue
