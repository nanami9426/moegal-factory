"""为共享的磁盘操作绑定文件网关的工作区、锁和请求流。"""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import BinaryIO

from anyio import CapacityLimiter, to_thread
from fastapi import Request
from fastapi.concurrency import contextmanager_in_threadpool

from .contracts import FileOperation
from .disk import WorkspaceError, file_errors, file_role
from .disk_operations import apply_operation, ordinary_parts, pending_file, write_errors
from .files import WorkspaceFiles, upload_folder
from .uploads import MAX_UPLOAD


def operate(files: WorkspaceFiles, body: FileOperation) -> None:
    """在同一工作区新建、移动、重命名、复制或删除文件和目录。

    Args:
        files: 已校验归属及执行位置的工作区。
        body: 操作类型、源和目标的完整相对路径，以及版本与递归删除要求。
    """
    with file_errors(), files.locked(removing=True):
        root = files._path([])
        if os.name == "nt":
            # 本机还要由网关检查 NTFS 短名称，避免它们绕开保留目录限制。
            for path in (body.path, body.destination):
                if path and file_role(path) == "regular":
                    files._path(ordinary_parts(path))
        if files.inline_uploads:
            uploads = root / "user_upload"
        else:
            volume = files.root.parent if files.kind == "session" else files.root
            uploads = upload_folder(volume, files.kind, files.owner, files.workspace_id)
        apply_operation(root, uploads, **body.model_dump())


@contextmanager
def _upload(files: WorkspaceFiles, path: str) -> Iterator[BinaryIO]:
    with write_errors(), files.locked(removing=True):
        target = files._path(ordinary_parts(path))
        with pending_file(target) as pending:
            with pending.open("xb") as stream:
                yield stream
                stream.flush()
                os.fsync(stream.fileno())


async def upload_file(files: WorkspaceFiles, path: str, size: int, request: Request) -> None:
    """把原始请求体分块写入工作区，不生成聊天附件或上传原件记录。

    Args:
        files: 要写入的工作区，只有本机允许超过云端单文件上限。
        path: 新文件的完整相对路径。
        size: 申报的字节数，必须与实际接收量一致。
        request: 提供字节流的 HTTP 请求。
    """
    if size < 0:
        raise WorkspaceError(422, "文件大小不能为负数。")
    if not files.inline_uploads and size > MAX_UPLOAD:
        raise WorkspaceError(413, "单文件上限为 32 MiB。")
    written = 0
    async with contextmanager_in_threadpool(_upload(files, path)) as stream:
        # 同一目录的请求可能正在默认线程池等待锁，持锁者不能再等该池的空位。
        limiter = CapacityLimiter(1)
        async for chunk in request.stream():
            written += len(chunk)
            if written > size:
                raise WorkspaceError(422, "文件超过申报大小。")
            if chunk:
                await to_thread.run_sync(stream.write, chunk, limiter=limiter)
        if written != size:
            raise WorkspaceError(422, "文件传输不完整。")
