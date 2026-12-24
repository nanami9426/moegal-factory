"""只接收 Harness 已鉴权的上传请求。云端使用独立原件目录，本机发布到命令目录。"""
import asyncio
import codecs
import errno
import hashlib
import os
import shutil
import stat
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

from anyio import open_file
from fastapi import APIRouter, Request
from fastapi.responses import Response, StreamingResponse
from starlette.background import BackgroundTask

from .binary import stream_response
from .contracts import Kind, WorkspaceError
from .files import file_errors, path_parts, safe_stat, upload_folder
from .images import MAX_SOURCE_BYTES, inspect_upload
from .local import LocalStorage

MAX_UPLOAD = 32 * 1024 * 1024
SCOPE_LIMIT = 256 * 1024 * 1024


def upload_name(name: str) -> str:
    if len(path_parts(name, False)) != 1 or len(name.encode("utf-8")) > 240:
        raise WorkspaceError(422, "文件名无效或过长。")
    return name


def _open_local_file(target: Path) -> BinaryIO:
    """打开经过检查的普通文件，核对句柄与路径指向同一个文件。"""
    with file_errors():
        before = safe_stat(target)
        if not stat.S_ISREG(before.st_mode):
            raise WorkspaceError(409, "请选择普通文件。")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        stream = os.fdopen(os.open(target, flags), "rb")
        try:
            current = os.fstat(stream.fileno())
            if not os.path.samestat(before, current) or current.st_nlink != 1:
                raise WorkspaceError(403, "原件路径已变化或指向链接。")
            return stream
        except BaseException:
            stream.close()
            raise


def open_local_upload(
    storage: LocalStorage,
    kind: str,
    owner: UUID,
    scope: UUID,
    name: str,
) -> BinaryIO:
    """在元数据锁释放前打开本机上传原件，由下载调用方负责关闭。

    Args:
        storage: 本机文件接口和命令使用的同一存储根目录。
        kind: 已授权的普通聊天或项目范围。
        owner: 账号编号。
        scope: 会话或项目编号。
        name: 上传记录中保存的文件名。
    """
    if kind not in ("session", "project"):
        raise WorkspaceError(422, "上传目录类型无效。")
    with file_errors():
        return _open_local_file(storage.uploads(kind, owner, scope) / upload_name(name))


def _download(stream: BinaryIO, *, image_only: bool = False) -> StreamingResponse:
    """限制视觉读取的实际字节数，避免索引建立后文件被本机命令替换或追加。"""
    if image_only and os.fstat(stream.fileno()).st_size > MAX_SOURCE_BYTES:
        stream.close()
        raise WorkspaceError(413, "图片原件超过 32 MiB。")

    def chunks() -> Iterator[bytes]:
        remaining = MAX_SOURCE_BYTES + 1
        while data := stream.read(min(64 * 1024, remaining)):
            yield data
            if image_only:
                remaining -= len(data)

    return StreamingResponse(
        chunks(), media_type="application/octet-stream", background=BackgroundTask(stream.close),
    )


def migrate_names(root: Path, workspace):
    """独占项目后保留旧的同名路径，避免只读挂载遮住用户原有资料。

    Args:
        root: 文件服务的外部工作区根目录。
        workspace: 根据账号和项目取得带租约的工作区。
    """
    for source in root.glob("*/*/user_upload"):
        try:
            project, owner = UUID(source.parent.name), UUID(source.parent.parent.name)
        except ValueError:
            continue
        managed = upload_folder(root, "project", owner, project)
        if managed.exists() and source.is_dir() and not source.is_symlink() and not any(source.iterdir()):
            continue
        with workspace(owner, project).locked(removing=True):
            dest = source.with_name("user_upload.legacy")
            index = 1
            while os.path.lexists(dest):
                index += 1
                dest = source.with_name(f"user_upload.legacy.{index}")
            source.rename(dest)


def upload_router(storage: LocalStorage | None = None) -> APIRouter:
    """共用上传协议，本机草稿在工作目录之外暂存，接纳后原子移动到 user_upload。

    Args:
        storage: 本机存储布局。未提供时使用沙箱网关的卷及配额预留机制。
    """
    router = APIRouter()

    def draft(root: Path, owner: UUID, item: UUID, *, create: bool = False) -> Path:
        if storage:
            return storage.draft(owner, item, create=create)
        base = root / ".uploads" / "draft" / str(owner)
        if create:
            base.mkdir(parents=True, exist_ok=True)
        return base / str(item)

    def original(root: Path, kind: Kind, owner: UUID, scope: UUID, name: str) -> Path:
        folder = storage.uploads(kind, owner, scope) if storage else upload_folder(root, kind, owner, scope)
        target = folder / upload_name(name)
        if storage:
            storage.check_file(target)
        return target

    @router.put("/staging/{owner}/{item}")
    async def stage(owner: UUID, item: UUID, size: int, request: Request) -> dict:
        """流式暂存原件，先核对声明长度，再发布完整的草稿。

        Args:
            owner: 所属账号。
            item: 上传草稿编号。
            size: 客户端申报的文件字节数。
            request: 提供原始字节流和当前文件服务配置。
        """
        if not storage and not 0 <= size <= MAX_UPLOAD:
            raise WorkspaceError(413, "单文件上限为 32 MiB。")
        if size < 0:
            raise WorkspaceError(422, "文件大小不能为负数。")
        written = 0
        digest = hashlib.sha256()
        temporary: Path | None = None
        try:
            destination = draft(request.app.state.root, owner, item, create=True)
            if storage and storage.check_file(destination):
                raise WorkspaceError(409, "草稿编号已存在。")
            pending = destination.with_suffix(".part")
            async with await open_file(pending, "xb") as stream:
                # 只有独占创建成功后才能清理，避免同一编号的重试误删尚在接收的草稿。
                temporary = pending
                async for chunk in request.stream():
                    written += len(chunk)
                    if written > size:
                        raise WorkspaceError(413, "文件超过申报大小。")
                    digest.update(chunk)
                    await stream.write(chunk)
            if written != size:
                raise WorkspaceError(422, "文件传输不完整。")
            image = await asyncio.to_thread(inspect_upload, temporary, written, local=storage is not None)
            os.replace(temporary, destination)
            temporary = None
        except OSError as exc:
            if exc.errno in (errno.ENOSPC, errno.EDQUOT) or getattr(exc, "winerror", None) in (39, 112):
                raise WorkspaceError(413, "暂存空间已满。") from None
            raise
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return {"size": written, "digest": digest.hexdigest(), "image": image}

    @router.get("/staging/{owner}/{item}")
    def read_draft(owner: UUID, item: UUID, request: Request):
        target = draft(request.app.state.root, owner, item)
        if storage:
            return _download(_open_local_file(target), image_only=True)
        if not target.is_file():
            raise WorkspaceError(404, "草稿已删除或过期。")
        return _download(target.open("rb"))

    def release(root, owner, item):
        if storage:
            return  # 本机草稿与目标目录在同一卷内，无跨目录配额副本。
        # 日志先于跨目录复制落盘，崩溃后可按草稿 ID 找回未发布的配额占用。
        marker = root / ".uploads" / "draft" / str(owner) / (str(item) + ".reservation")
        if marker.exists():
            kind, scope = marker.read_text("ascii").split("/")
            reserved = upload_folder(root, kind, owner, UUID(scope)).parent / (str(item) + ".part")
            unpublished = reserved.exists()
            reserved.unlink(missing_ok=True)
            if unpublished and kind == "session" and not (root / ".sessions" / str(owner) / scope).exists():
                # 尚未创建会话的草稿也可能在事务回滚时释放最后一份预留。
                # 已建立的普通工作区可能有沙箱挂载着空原件目录，留给会话删除时处理。
                folder = reserved.parent / "user_upload"
                if folder.is_dir() and not any(folder.iterdir()) and not any(reserved.parent.glob("*.part")):
                    with suppress(OSError):
                        folder.rmdir()
                        reserved.parent.rmdir()
            marker.unlink(missing_ok=True)

    @router.delete("/staging/{owner}/{item}/reservation", status_code=204)
    def unreserve(owner: UUID, item: UUID, request: Request):
        release(request.app.state.root, owner, item)
        return Response(status_code=204)

    @router.delete("/staging/{owner}/{item}", status_code=204)
    def discard(owner: UUID, item: UUID, request: Request):
        release(request.app.state.root, owner, item)
        target = draft(request.app.state.root, owner, item)
        target.unlink(missing_ok=True)
        target.with_suffix(".part").unlink(missing_ok=True)
        target.with_suffix(".new").unlink(missing_ok=True)
        return Response(status_code=204)

    base = "/uploads/{kind}/{owner}/{scope}"

    def reserve(
        kind: Kind, owner: UUID, scope: UUID, item: UUID, request: Request, name: str | None = None,
    ) -> Response:
        """预留目标卷空间，写完后由发布接口移入只读目录。

        Args:
            kind: project 为项目，session 为普通聊天。
            owner: 所有者账号 UUID。
            scope: 对应的项目或会话 UUID。
            item: 已完成上传的草稿 UUID。
            request: 用于取得网关配置和项目配额检查的内部请求。
            name: 本机发布目标文件名，绑定事务提交前检查命令创建的同名文件。
        """
        root = request.app.state.root
        release(root, owner, item)
        if storage:
            if not storage.check_file(storage.draft(owner, item)):
                raise WorkspaceError(404, "草稿已删除或过期。")
            # 本机接纳事务可能回滚，真正发布时才创建普通聊天的工作目录。
            folder = storage.uploads(kind, owner, scope)
            if name is not None and storage.check_file(folder / upload_name(name)):
                raise WorkspaceError(409, "上传目录已有同名文件，请更换名称。")
            return Response(status_code=204)
        folder = upload_folder(root, kind, owner, scope)
        folder.mkdir(parents=True, exist_ok=True)
        source = root / ".uploads" / "draft" / str(owner) / str(item)
        marker = source.with_suffix(".reservation")
        pending_marker = source.with_suffix(".new")
        pending_marker.write_text(f"{kind}/{scope}", "ascii")
        os.replace(pending_marker, marker)
        try:
            with source.open("rb") as src, (folder.parent / (str(item) + ".part")).open("wb") as dest:
                shutil.copyfileobj(src, dest, 64 * 1024)
        except OSError as exc:
            release(root, owner, item)
            if exc.errno in (errno.ENOSPC, errno.EDQUOT):
                raise WorkspaceError(413, "存储空间或项目配额已满。") from None
            raise
        return Response(status_code=204)

    @router.put(base + "/{item}/reservation", status_code=204)
    def reserve_upload(
        kind: Kind, owner: UUID, scope: UUID, item: UUID, request: Request, name: str | None = None,
    ) -> Response:
        with request.app.state.upload_scope(kind, owner, scope):
            return reserve(kind, owner, scope, item, request, name)

    def publish(kind: Kind, owner: UUID, scope: UUID, item: UUID, name: str, request: Request) -> Response:
        if storage:
            folder = storage.uploads(kind, owner, scope, create=True)
            storage.publish(storage.draft(owner, item), folder / upload_name(name))
            return Response(status_code=204)
        folder = upload_folder(request.app.state.root, kind, owner, scope)
        target = folder / upload_name(name)
        if not target.exists():
            prepared = folder.parent / (str(item) + ".part")
            if not prepared.is_file():
                # 不确定的跨服务回执可重放，暂存原件会一直保留到成功发布。
                reserve(kind, owner, scope, item, request)
            os.replace(prepared, target)
        return Response(status_code=204)

    @router.put(base + "/{item}", status_code=204)
    def publish_upload(
        kind: Kind, owner: UUID, scope: UUID, item: UUID, name: str, request: Request,
    ) -> Response:
        with request.app.state.upload_scope(kind, owner, scope):
            return publish(kind, owner, scope, item, name, request)

    @router.head(base + "/file")
    @router.get(base + "/file")
    def download(
        kind: Kind,
        owner: UUID,
        scope: UUID,
        name: str,
        request: Request,
        image: bool = False,
        preview: bool = False,
    ) -> Response:
        if storage:
            stream = open_local_upload(storage, kind, owner, scope, name)
        else:
            target = original(request.app.state.root, kind, owner, scope, name)
            stream = _open_local_file(target)
        if image and os.fstat(stream.fileno()).st_size > MAX_SOURCE_BYTES:
            stream.close()
            raise WorkspaceError(413, "图片原件超过 32 MiB。")
        return stream_response(stream, name, request, preview=preview)

    @router.get(base + "/text")
    def read(kind: Kind, owner: UUID, scope: UUID, name: str, request: Request, offset: int = 0):
        target = original(request.app.state.root, kind, owner, scope, name)
        if not target.is_file():
            raise WorkspaceError(404, "文件已删除。")
        if not 0 <= offset <= target.stat().st_size:
            raise WorkspaceError(422, "读取位置无效。")
        with target.open("rb") as stream:
            stream.seek(offset)
            data = stream.read(16 * 1024 + 1)
        decoder = codecs.getincrementaldecoder("utf-8")()
        try:
            chunk = data[:16 * 1024]
            text = decoder.decode(chunk, final=len(data) <= len(chunk))
            if "\x00" in text:
                raise UnicodeError
        except UnicodeError:
            location = "本机工作目录" if storage else "沙箱"
            raise WorkspaceError(415, f"此文件无法按 UTF-8 文本读取，可在{location}中处理。") from None
        following = offset + len(chunk) - len(decoder.getstate()[0])
        return {"text": text, "offset": offset, "next_offset": following if len(data) > len(chunk) else None}

    @router.delete(base + "/file", status_code=204)
    def remove(
        kind: Kind,
        owner: UUID,
        scope: UUID,
        name: str,
        request: Request,
        item: UUID | None = None,
    ) -> Response:
        # 本机使用移动发布，草稿仍在时发布尚未成功。同名文件可能由本机命令创建。
        if storage and item and storage.check_file(storage.draft(owner, item)):
            return Response(status_code=204)
        original(request.app.state.root, kind, owner, scope, name).unlink(missing_ok=True)
        return Response(status_code=204)

    @router.delete(base, status_code=204)
    def remove_folder(kind: Kind, owner: UUID, scope: UUID, request: Request):
        # 本机 user_upload 的父目录还保存了命令结果，不能随上传区一起删除。
        directory = (
            storage.uploads(kind, owner, scope) if storage
            else upload_folder(request.app.state.root, kind, owner, scope).parent
        )
        if directory.exists():
            shutil.rmtree(directory)
        return Response(status_code=204)
    return router
