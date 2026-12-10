"""只接收 Harness 已鉴权的上传请求。暂存和原件都位于沙箱可写目录之外。"""
import asyncio
import codecs
import errno
import hashlib
import os
import shutil
from contextlib import suppress
from pathlib import Path
from typing import Literal
from uuid import UUID

from anyio import open_file
from fastapi import APIRouter, Request
from fastapi.responses import Response, StreamingResponse
from starlette.background import BackgroundTask

from .contracts import WorkspaceError
from .files import path_parts, upload_folder
from .images import inspect_image

MAX_UPLOAD = 32 * 1024 * 1024
SCOPE_LIMIT = 256 * 1024 * 1024
Kind = Literal["project", "session"]


def upload_name(name: str) -> str:
    if len(path_parts(name, False)) != 1 or len(name.encode("utf-8")) > 240:
        raise WorkspaceError(422, "文件名无效或过长。")
    return name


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


def upload_router() -> APIRouter:
    router = APIRouter()

    @router.put("/staging/{owner}/{item}")
    async def stage(owner: UUID, item: UUID, size: int, request: Request):
        if not 0 <= size <= MAX_UPLOAD:
            raise WorkspaceError(413, "单文件上限为 32 MiB。")
        base = request.app.state.root / ".uploads" / "draft" / str(owner)
        base.mkdir(parents=True, exist_ok=True)
        destination = base / str(item)
        written = 0
        digest = hashlib.sha256()
        temporary = destination.with_suffix(".part")
        try:
            async with await open_file(temporary, "xb") as stream:
                async for chunk in request.stream():
                    written += len(chunk)
                    if written > size:
                        raise WorkspaceError(413, "文件超过申报大小。")
                    digest.update(chunk)
                    await stream.write(chunk)
            if written != size:
                raise WorkspaceError(422, "文件传输不完整。")
            os.replace(temporary, destination)
        except OSError as exc:
            if exc.errno in (errno.ENOSPC, errno.EDQUOT):
                raise WorkspaceError(413, "暂存空间已满。") from None
            raise
        finally:
            temporary.unlink(missing_ok=True)
        image = await asyncio.to_thread(lambda: inspect_image(destination.read_bytes()))
        return {"size": written, "digest": digest.hexdigest(), "image": image}

    @router.get("/staging/{owner}/{item}")
    def read_draft(owner: UUID, item: UUID, request: Request):
        target = request.app.state.root / ".uploads" / "draft" / str(owner) / str(item)
        if not target.is_file():
            raise WorkspaceError(404, "草稿已删除或过期。")
        stream = target.open("rb")
        return StreamingResponse(iter(lambda: stream.read(64 * 1024), b""),
                                 media_type="application/octet-stream", background=BackgroundTask(stream.close))

    def release(root, owner, item):
        # 日志先于跨目录复制落盘，崩溃后可按草稿 ID 找回未发布的配额占用。
        marker = root / ".uploads" / "draft" / str(owner) / (str(item) + ".reservation")
        if marker.exists():
            kind, scope = marker.read_text("ascii").split("/")
            reserved = upload_folder(root, kind, owner, UUID(scope)).parent / (str(item) + ".part")
            unpublished = reserved.exists()
            reserved.unlink(missing_ok=True)
            if unpublished and kind == "session":
                # 尚未创建会话的草稿也可能在事务回滚时释放最后一份预留。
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
        target = request.app.state.root / ".uploads" / "draft" / str(owner) / str(item)
        target.unlink(missing_ok=True)
        target.with_suffix(".part").unlink(missing_ok=True)
        target.with_suffix(".new").unlink(missing_ok=True)
        return Response(status_code=204)

    base = "/uploads/{kind}/{owner}/{scope}"

    @router.put(base + "/{item}/reservation", status_code=204)
    def reserve(kind: Kind, owner: UUID, scope: UUID, item: UUID, request: Request):
        """预留目标卷空间，写完后由发布接口移入只读目录。

        Args:
            kind: project 为项目，session 为普通聊天。
            owner: 所有者账号 UUID。
            scope: 对应的项目或会话 UUID。
            item: 已完成上传的草稿 UUID。
            request: 用于取得网关配置和项目配额检查的内部请求。
        """
        root = request.app.state.root
        release(root, owner, item)
        if kind == "project":
            request.app.state.ensure_upload_project(owner, scope)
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

    @router.put(base + "/{item}", status_code=204)
    def publish(kind: Kind, owner: UUID, scope: UUID, item: UUID, name: str, request: Request):
        folder = upload_folder(request.app.state.root, kind, owner, scope)
        target = folder / upload_name(name)
        if not target.exists():
            prepared = folder.parent / (str(item) + ".part")
            if not prepared.is_file():
                # 不确定的跨服务回执可重放，暂存原件会一直保留到成功发布。
                reserve(kind, owner, scope, item, request)
            os.replace(prepared, target)
        return Response(status_code=204)

    @router.get(base + "/file")
    def download(kind: Kind, owner: UUID, scope: UUID, name: str, request: Request):
        target = upload_folder(request.app.state.root, kind, owner, scope) / upload_name(name)
        if not target.is_file():
            raise WorkspaceError(404, "文件已删除。")
        stream = target.open("rb")
        return StreamingResponse(iter(lambda: stream.read(64 * 1024), b""), media_type="application/octet-stream",
                                 background=BackgroundTask(stream.close))

    @router.get(base + "/text")
    def read(kind: Kind, owner: UUID, scope: UUID, name: str, request: Request, offset: int = 0):
        target = upload_folder(request.app.state.root, kind, owner, scope) / upload_name(name)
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
            raise WorkspaceError(415, "此文件无法按 UTF-8 文本读取，可在沙箱中处理。") from None
        following = offset + len(chunk) - len(decoder.getstate()[0])
        return {"text": text, "offset": offset, "next_offset": following if len(data) > len(chunk) else None}

    @router.delete(base + "/file", status_code=204)
    def remove(kind: Kind, owner: UUID, scope: UUID, name: str, request: Request):
        folder = upload_folder(request.app.state.root, kind, owner, scope)
        (folder / upload_name(name)).unlink(missing_ok=True)
        return Response(status_code=204)

    @router.delete(base, status_code=204)
    def remove_folder(kind: Kind, owner: UUID, scope: UUID, request: Request):
        directory = upload_folder(request.app.state.root, kind, owner, scope).parent
        if directory.exists():
            shutil.rmtree(directory)
        return Response(status_code=204)
    return router
