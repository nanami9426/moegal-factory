"""普通工作文件的目录操作与流式上传。原件只允许单向复制。"""

import errno
import os
import shutil
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO

from anyio import CapacityLimiter, to_thread
from fastapi import Request
from fastapi.concurrency import contextmanager_in_threadpool

from .contracts import FileOperation, WorkspaceError, file_role, file_version
from .files import WorkspaceFiles, file_errors, path_parts, safe_stat, upload_folder
from .uploads import MAX_UPLOAD, _open_local_file


@contextmanager
def _writing(files: WorkspaceFiles) -> Iterator[None]:
    """取得覆盖整个操作的独占租约，区分磁盘空间不足与其他 IO 错误。

    Args:
        files: 目标工作区。目录操作期间不能有前台或后台沙箱挂载。
    """
    with file_errors(), files.locked(removing=True):
        try:
            yield
        except OSError as exc:
            if exc.errno in (errno.ENOSPC, errno.EDQUOT) or getattr(exc, "winerror", None) in (39, 112):
                raise WorkspaceError(413, "工作区空间不足。") from None
            raise


def _ordinary(path: str) -> list[str]:
    parts = path_parts(path, allow_root=False)
    if file_role(parts[0]) != "regular":
        raise WorkspaceError(403, "不能修改上传原件或记忆目录。")
    return parts


def _original(files: WorkspaceFiles, parts: list[str]) -> Path:
    """从独立原件区取单个文件。普通会话不开放按路径浏览原件的权限。

    Args:
        files: 已由 Harness 核对附件归属的工作区。
        parts: 已校验的路径分量，首段必须是 user_upload。
    """
    if len(parts) != 2 or parts[0] != "user_upload":
        raise WorkspaceError(403, "只允许复制单个上传原件。")
    root = files._path([])
    if files.inline_uploads:
        folder = root / "user_upload"
    else:
        root = files.root.parent if files.kind == "session" else files.root
        folder = upload_folder(root, files.kind, files.owner, files.workspace_id)
    current = root
    for part in folder.relative_to(root).parts:
        current /= part
        if not stat.S_ISDIR(safe_stat(current).st_mode):
            raise WorkspaceError(409, "原件目录不可用。")
    source = folder / parts[1]
    if not stat.S_ISREG(safe_stat(source).st_mode):
        raise WorkspaceError(403, "只允许复制单个上传原件。")
    return source


def _require_absent(target: Path) -> None:
    try:
        safe_stat(target)
    except FileNotFoundError:
        return
    raise WorkspaceError(409, "目标已存在，请更换名称。")


@contextmanager
def _pending(target: Path) -> Iterator[Path]:
    """临时目录与目标共享卷和配额，校验完整后一次改名，失败时仅清理本次副本。

    Args:
        target: 不能覆盖的完整目标路径，父目录已经过检查。
    """
    _require_absent(target)
    with TemporaryDirectory(dir=target.parent) as folder:
        pending = Path(folder) / "data"
        yield pending
        # 本机命令没有沙箱隔离，传输过程中也可能在目标位置写入文件。
        _require_absent(target)
        pending.rename(target)


def _tree(source: Path) -> Iterator[tuple[Path, os.stat_result]]:
    """逐层检查目录树，不跟随软链接、硬链接和 Windows 目录联接。"""
    pending = [source]
    while pending:
        path = pending.pop()
        info = safe_stat(path)
        yield path, info
        if stat.S_ISDIR(info.st_mode):
            pending.extend(path.iterdir())


def _copy(source: Path, target: Path) -> None:
    with _pending(target) as pending:
        for path, info in _tree(source):
            destination = pending / path.relative_to(source)
            if stat.S_ISDIR(info.st_mode):
                destination.mkdir()
                continue
            with _open_local_file(path) as reader, destination.open("xb") as writer:
                shutil.copyfileobj(reader, writer, length=1024 * 1024)
                writer.flush()
                os.fsync(writer.fileno())
                if file_version(os.fstat(reader.fileno())) != file_version(info):
                    raise WorkspaceError(409, "复制期间源文件已变化。")


def operate(files: WorkspaceFiles, body: FileOperation) -> None:
    """在同一工作区新建、移动、重命名、复制或删除文件和目录。

    Args:
        files: 已校验归属及执行位置的工作区。
        body: 操作类型、源和目标的完整相对路径，以及版本与递归删除要求。
    """
    with _writing(files):
        if body.action in ("mkdir", "delete") and body.destination is not None:
            raise WorkspaceError(422, "此操作无需目标路径。")
        if body.action == "copy" and file_role(body.path) == "upload":
            source = _original(files, path_parts(body.path, allow_root=False))
        else:
            source = files._path(_ordinary(body.path))
        if body.action == "mkdir":
            _require_absent(source)
            source.mkdir()
            return

        info = safe_stat(source)
        if body.expected_version is not None and file_version(info) != body.expected_version:
            raise WorkspaceError(409, "文件或目录已变化，请刷新后重试。")
        directory = stat.S_ISDIR(info.st_mode)
        if body.action == "delete":
            if not directory:
                source.unlink()
                return
            if not body.recursive:
                try:
                    source.rmdir()
                except OSError as exc:
                    if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
                        raise WorkspaceError(409, "目录非空，请确认递归删除。") from None
                    raise
                return
            # 删除或移动前先检查整棵树，发现链接时不应已删掉其他文件。
            for _ in _tree(source):
                pass
            shutil.rmtree(source)
            return

        if not body.destination:
            raise WorkspaceError(422, "请指定目标路径。")
        target = files._path(_ordinary(body.destination))
        if body.action == "rename" and source.parent != target.parent:
            raise WorkspaceError(422, "重命名不能改变父目录，请使用移动。")
        if directory and target.parent.resolve().is_relative_to(source.resolve()):
            raise WorkspaceError(409, "不能将目录放入自身或子目录。")
        if body.action == "copy":
            _copy(source, target)
        else:
            _require_absent(target)
            if directory:
                for _ in _tree(source):
                    pass
            source.rename(target)


@contextmanager
def _upload(files: WorkspaceFiles, path: str) -> Iterator[BinaryIO]:
    with _writing(files):
        target = files._path(_ordinary(path))
        with _pending(target) as pending:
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
