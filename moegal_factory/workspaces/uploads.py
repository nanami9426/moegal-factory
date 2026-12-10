"""上传原件的账号、配额和生命周期。磁盘发布与删除均可在中断后重放。"""
import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import PurePath
from uuid import uuid4

import httpx
from pydantic import BaseModel, Field

from filesystem_service.contracts import WorkspaceError
from filesystem_service.uploads import MAX_UPLOAD, SCOPE_LIMIT, upload_name
from filesystem_service.images import MAX_TURN_IMAGES, inspect_image


class UploadRef(BaseModel):
    id: str
    name: str
    size: int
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
            if len(data) + len(chunk) > MAX_UPLOAD:
                raise WorkspaceError(413, "图片原件超过 32 MiB。")
            data.extend(chunk)
        return bytes(data)
    except httpx.RequestError:
        raise WorkspaceError(503, "暂时无法读取图片原件。") from None
    finally:
        await response.aclose()


@dataclass(frozen=True)
class UploadScope:
    owner: str
    kind: str
    key: str

    @property
    def url(self):
        return f"/uploads/{self.kind}/{self.owner}/{self.key}"


class Uploads:
    """管理上传索引，并通过服务凭证访问文件网关。

    Args:
        pool: Harness 的 PostgreSQL 连接池。
        client: 已设置 Filesystem 服务凭证的 HTTP 客户端。
    """

    def __init__(self, pool, client):
        self.pool = pool
        self.client = client

    async def request(self, method, path, *, stream=False, **kwargs):
        try:
            req = self.client.build_request(method, path, timeout=120, **kwargs)
            response = await self.client.send(req, stream=stream)
        except httpx.RequestError:
            raise WorkspaceError(503, "文件服务暂时不可用。") from None
        if not response.is_success:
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

    async def stage(self, owner, name, size, chunks, *, request_key=None, scope=None):
        """预留申报大小，向网关转发字节，成功后将草稿标为可发送。

        Args:
            owner: 登录账号 ID。
            name: 用户看到的文件名。
            size: 申报的字节数，网关独立核对。
            chunks: 上传请求的异步字节流。
            request_key: 客户端为同一次上传重试复用的 UUID。
            scope: 面板的最终目录，输入框草稿为空。
        """
        name = upload_name(name)
        if not 0 <= size <= MAX_UPLOAD:
            raise WorkspaceError(413, "单文件上限为 32 MiB。")
        item = str(uuid4())
        intent = scope.url if scope else "draft"
        request_key = str(request_key) if request_key else None
        async with self.pool.acquire() as db, db.transaction():
            await db.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,3))", owner)
            previous = None
            if request_key:
                previous = await db.fetchrow("SELECT * FROM moegal_uploads WHERE owner=$1 AND request_key=$2", owner, request_key)
            if not previous:
                used = await db.fetchval("SELECT coalesce(sum(size),0) FROM moegal_uploads WHERE owner=$1 AND kind IS NULL", owner)
                if used + size > SCOPE_LIMIT:
                    raise WorkspaceError(413, "草稿上传空间已满。")
                await db.execute("""INSERT INTO moegal_uploads(id,owner,name,size,state,original_name,request_key,intent)
                    VALUES($1,$2,$3,$4,'receiving',$3,$5,$6)""", item, owner, name, size, request_key, intent)
        if previous:
            if (previous["original_name"], previous["size"], previous["intent"]) != (name, size, intent):
                raise WorkspaceError(409, "同一上传请求的文件或目录已改变。")
            if previous["state"] not in ("draft", "publishing", "ready"):
                raise WorkspaceError(409, "上一份上传正在处理，请稍后重试。")
            digest = hashlib.sha256()
            received = 0
            async with asyncio.timeout(600):
                async for chunk in chunks:
                    received += len(chunk)
                    if received > size:
                        raise WorkspaceError(413, "文件超过申报大小。")
                    digest.update(chunk)
            if digest.hexdigest() != previous["digest"] or received != size:
                raise WorkspaceError(409, "重试上传的文件内容已改变。")
            return upload_ref(previous)
        try:
            async with asyncio.timeout(600):
                response = await self.request("PUT", f"/staging/{owner}/{item}", params={"size": size}, content=chunks)
            data = response.json()
            image = data.get("image", {})
            await self.pool.execute("UPDATE moegal_uploads SET state='draft',digest=$2,image_info=$3 WHERE id=$1",
                                    item, data["digest"], json.dumps(image))
        except BaseException:
            await self.pool.execute("UPDATE moegal_uploads SET state='deleting' WHERE id=$1", item)
            try:
                await self.sync(item)
            except WorkspaceError:
                pass
            raise
        return UploadRef(id=item, name=name, size=size, **image)

    @asynccontextmanager
    async def admission(self, scope, ids, store=None, *, new_session=False, supports_images: bool | None = None):
        """在同一数据库事务内绑定草稿和保存接收它的消息；磁盘发布可重试。

        Args:
            scope: 从已鉴权项目或会话推导的目录。
            ids: 按用户选择顺序排列的附件 ID。
            store: 当前聊天存储；面板直接发布时为空。
            new_session: 允许在本事务内创建尚不存在的普通会话。
            supports_images: 聊天模型的视觉能力；文件面板不限制图片。
        """
        from ..chat.store import ChatStore, TransactionPool

        if not ids:
            yield [], store
            return
        async with self.pool.acquire() as db, db.transaction():
            await db.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,3))", scope.key)
            if scope.kind == "project":
                if not await db.fetchval("SELECT 1 FROM workspaces WHERE id=$1 AND owner_id=$2 AND state='active' FOR SHARE",
                                         scope.key, scope.owner):
                    raise WorkspaceError(404, "项目不存在。")
            else:
                await db.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,1))", scope.key)
                if await db.fetchval("SELECT 1 FROM moegal_deleted_sessions WHERE session_id=$1", scope.key):
                    raise WorkspaceError(410, "聊天已删除。")
                if not new_session and not await db.fetchval("SELECT 1 FROM moegal_conv_records WHERE conversation_id=$1 AND scope=$2",
                                                             scope.key, scope.owner):
                    raise WorkspaceError(404, "会话不存在。")
            names = await db.fetch("SELECT name,size FROM moegal_uploads WHERE owner=$1 AND kind=$2 AND scope=$3",
                                   scope.owner, scope.kind, scope.key)
            taken = {row["name"].casefold() for row in names}
            used = sum(row["size"] for row in names)
            refs = []
            newly_bound = []
            rows = await db.fetch("SELECT * FROM moegal_uploads WHERE owner=$1 AND id=ANY($2::text[]) AND (state<>'draft' OR created > now()-interval '24 hours') ORDER BY id FOR UPDATE",
                                  scope.owner, [str(item) for item in ids])
            by_id = {row["id"]: row for row in rows}
            for item in ids:
                row = by_id.get(str(item))
                if row is None or row["state"] not in ("draft", "publishing", "ready"):
                    raise WorkspaceError(422, "附件已删除或过期，请重新选择。")
                if row["kind"] is not None:
                    if (row["kind"], row["scope"]) != (scope.kind, scope.key):
                        raise WorkspaceError(404, "附件不在本聊天的文件目录中。")
                if row["image_info"] is None:
                    # 老附件尚未记录格式；持行锁读取，避免同名重传改变原件。
                    response = None
                    if row["state"] in ("draft", "publishing"):
                        try:
                            response = await self.request("GET", f"/staging/{scope.owner}/{item}", stream=True)
                        except WorkspaceError as exc:
                            if row["state"] != "publishing" or exc.status != 404:
                                raise
                    if response is None:
                        response = await self.request("GET", scope.url + "/file", params={"name": row["name"]}, stream=True)
                    image = await asyncio.to_thread(inspect_image, await read_image_bytes(response))
                    await db.execute("UPDATE moegal_uploads SET image_info=$2 WHERE id=$1", row["id"], json.dumps(image))
                    row = {**dict(row), "image_info": json.dumps(image)}
                if row["kind"] is not None:
                    refs.append(upload_ref(row))
                    continue
                used += row["size"]
                if used > SCOPE_LIMIT:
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
                newly_bound.append(row["id"])
                await db.execute("UPDATE moegal_uploads SET kind=$2,scope=$3,name=$4,state='publishing' WHERE id=$1",
                                 row["id"], scope.kind, scope.key, name)
                refs.append(upload_ref(row, name=name))
            if supports_images is not None:
                refs = numbered_images(refs, supports_images)
            try:
                for item in newly_bound:
                    await self.request("PUT", f"{scope.url}/{item}/reservation")
                if scope.kind == "session" and newly_bound:
                    await db.execute("INSERT INTO moegal_session_upload_dirs VALUES($1,$2) ON CONFLICT DO NOTHING",
                                     scope.owner, scope.key)
                yield refs, ChatStore(TransactionPool(db)) if store else None
            except BaseException:
                for item in newly_bound:
                    try:
                        await self.request("DELETE", f"/staging/{scope.owner}/{item}/reservation")
                    except WorkspaceError:
                        pass  # 文件网关恢复后，草稿过期清理仍能通过磁盘日志释放空间。
                raise

    async def sync(self, item):
        """持行锁完成发布或删除，避免同名重传与旧文件清理交错。

        Args:
            item: 上传原件的稳定 ID。
        """
        async with self.pool.acquire() as db, db.transaction():
            row = await db.fetchrow("SELECT * FROM moegal_uploads WHERE id=$1 FOR UPDATE", str(item))
            if not row or row["state"] not in ("publishing", "deleting"):
                return
            draft = f"/staging/{row['owner']}/{item}"
            if row["kind"]:
                scope = UploadScope(row["owner"], row["kind"], row["scope"])
                params = {"name": row["name"]}
                if row["state"] == "publishing":
                    await self.request("PUT", f"{scope.url}/{item}", params=params)
                else:
                    await self.request("DELETE", scope.url + "/file", params=params)
            await self.request("DELETE", draft)
            if row["state"] == "deleting":
                await db.execute("DELETE FROM moegal_uploads WHERE id=$1", str(item))
            else:
                await db.execute("UPDATE moegal_uploads SET state='ready' WHERE id=$1", str(item))

    async def has_files(self, scope):
        return await self.pool.fetchval("""SELECT 1 FROM moegal_uploads WHERE owner=$1 AND kind=$2 AND scope=$3
            AND state IN ('ready','publishing') LIMIT 1""", scope.owner, scope.kind, scope.key)

    async def list(self, scope):
        rows = await self.pool.fetch("""SELECT * FROM moegal_uploads WHERE owner=$1 AND kind=$2 AND scope=$3
            AND state IN ('ready','publishing') ORDER BY created,id""", scope.owner, scope.kind, scope.key)
        return [upload_ref(row) for row in rows]

    async def draft_bytes(self, owner: str, item: UUID) -> bytes:
        async with self.pool.acquire() as db, db.transaction():
            exists = await db.fetchval("""SELECT 1 FROM moegal_uploads WHERE owner=$1 AND id=$2
                AND state='draft' AND created > now()-interval '24 hours' FOR SHARE""", owner, str(item))
            if not exists:
                raise WorkspaceError(404, "草稿已删除或过期。")
            response = await self.request("GET", f"/staging/{owner}/{item}", stream=True)
            return await read_image_bytes(response)

    async def image_bytes(self, scope: UploadScope, item: UUID) -> tuple[str, bytes]:
        digest = await self.pool.fetchval("""SELECT digest FROM moegal_uploads WHERE owner=$1 AND kind=$2
            AND scope=$3 AND id=$4 AND state IN ('ready','publishing')""", scope.owner, scope.kind, scope.key, str(item))
        name, response = await self.resource(scope, item, "file")
        data = await read_image_bytes(response)
        if digest and hashlib.sha256(data).hexdigest() != digest:
            raise WorkspaceError(415, "图片原件内容已改变，无法校验。")
        return name, data

    async def resource(self, scope, item, operation, *, offset=0):
        """校验归属并打开原件，保持文件引用与本次读取一致。

        Args:
            scope: 已鉴权的项目或会话。
            item: 上传原件的稳定 ID。
            operation: file 下载字节，text 读取 UTF-8 片段。
            offset: 读取文本时的起始字节位置。
        """
        row = await self.pool.fetchrow("""SELECT * FROM moegal_uploads WHERE owner=$1 AND kind=$2 AND scope=$3
            AND id=$4 AND state IN ('ready','publishing')""", scope.owner, scope.kind, scope.key, str(item))
        if row is None:
            raise WorkspaceError(404, "文件已删除或不可访问。")
        if row["state"] == "publishing":
            await self.sync(item)
        # 保持行锁直到网关打开文件，防止删除加同名重传让旧 ID 指向新的字节。
        async with self.pool.acquire() as db, db.transaction():
            if not await db.fetchval("SELECT 1 FROM moegal_uploads WHERE id=$1 AND state='ready' FOR SHARE", str(item)):
                raise WorkspaceError(404, "文件已删除。")
            params = {"name": row["name"]}
            if operation == "text":
                params["offset"] = offset
            response = await self.request("GET", scope.url + "/" + operation, params=params, stream=operation == "file")
            return row["name"], response

    async def delete(self, owner, item, scope=None):
        async with self.pool.acquire() as db, db.transaction():
            row = await db.fetchrow("SELECT * FROM moegal_uploads WHERE owner=$1 AND id=$2 FOR UPDATE", owner, str(item))
            if not row or (row["kind"], row["scope"]) != ((scope.kind, scope.key) if scope else (None, None)):
                raise WorkspaceError(404, "文件不存在。")
            await db.execute("UPDATE moegal_uploads SET state='deleting' WHERE id=$1", str(item))
        await self.sync(item)

    async def cleanup_session(self, owner, key):
        if await self.pool.fetchval("SELECT 1 FROM moegal_upload_cleanup WHERE owner=$1 AND session_id=$2", owner, key):
            await self.request("DELETE", UploadScope(owner, "session", key).url)
            await self.pool.execute("DELETE FROM moegal_upload_cleanup WHERE owner=$1 AND session_id=$2", owner, key)

    async def recover(self):
        # 同步首轮若在保存会话前崩溃，清理没有会话记录的临时快照。
        await self.pool.execute("""DELETE FROM moegal_image_snapshots s WHERE s.created < now()-interval '24 hours'
            AND NOT EXISTS(SELECT 1 FROM moegal_conv_records r WHERE r.conversation_id=s.session_id AND r.scope=s.owner)""")
        await self.pool.execute("""UPDATE moegal_uploads SET state='deleting' WHERE
            (state='draft' AND created < now()-interval '24 hours') OR
            (state='receiving' AND created < now()-interval '1 hour') OR
            (kind='project' AND EXISTS(SELECT 1 FROM moegal_deleted_workspaces WHERE id=scope))""")
        rows = await self.pool.fetch("SELECT id FROM moegal_uploads WHERE state IN ('publishing','deleting') ORDER BY created")
        for row in rows:
            try:
                await self.sync(row["id"])
            except WorkspaceError:
                continue
        for row in await self.pool.fetch("SELECT * FROM moegal_upload_cleanup"):
            try:
                await self.cleanup_session(row["owner"], row["session_id"])
            except WorkspaceError:
                continue
