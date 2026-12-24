"""文件网关和沙箱内共用的磁盘操作，只依赖标准库及同包的 disk。"""

import errno
import os
import shutil
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO

from .disk import WorkspaceError, file_errors, file_role, file_version, path_parts, safe_stat


@contextmanager
def write_errors() -> Iterator[None]:
    """将工作区配额耗尽或磁盘已满与其他 IO 错误区分开。"""
    with file_errors():
        try:
            yield
        except OSError as exc:
            if exc.errno in (errno.ENOSPC, errno.EDQUOT) or getattr(exc, "winerror", None) in (39, 112):
                raise WorkspaceError(413, "工作区空间不足。") from None
            raise


def open_regular_file(target: Path) -> BinaryIO:
    """打开普通文件，核对句柄和路径指向同一文件，由调用方关闭。

    Args:
        target: 已逐层检查过父目录的文件路径。
    """
    with file_errors():
        before = safe_stat(target)
        if not stat.S_ISREG(before.st_mode):
            raise WorkspaceError(409, "请选择普通文件。")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        stream = os.fdopen(os.open(target, flags), "rb")
        try:
            current = os.fstat(stream.fileno())
            if not os.path.samestat(before, current) or current.st_nlink != 1:
                raise WorkspaceError(403, "文件路径已变化或指向链接。")
            return stream
        except BaseException:
            stream.close()
            raise


def ordinary_parts(path: str) -> list[str]:
    parts = path_parts(path, allow_root=False)
    if file_role(parts[0]) != "regular":
        raise WorkspaceError(403, "不能修改上传原件或记忆目录。")
    return parts


def _check_directory(root: Path, directory: Path) -> None:
    """从受信任的根开始逐层拒绝目录链接及同名文件。"""
    current = root
    for part in ("", *directory.relative_to(root).parts):
        current /= part
        if not stat.S_ISDIR(safe_stat(current).st_mode):
            raise WorkspaceError(409, "父路径必须是目录。")


def _ordinary(root: Path, path: str) -> Path:
    target = root.joinpath(*ordinary_parts(path))
    _check_directory(root, target.parent)
    return target


def _original(root: Path, uploads: Path, path: str) -> Path:
    parts = path_parts(path, allow_root=False)
    if len(parts) != 2 or parts[0] != "user_upload":
        raise WorkspaceError(403, "只允许复制单个上传原件。")
    source = uploads / parts[1]
    # 云端网关的原件目录和工作目录同卷但独立，从共同的卷根开始逐层校验。
    _check_directory(Path(os.path.commonpath((root, uploads))), uploads)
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
def pending_file(target: Path) -> Iterator[Path]:
    """临时目录与目标共享卷和配额，校验完整后一次改名，失败时仅清理本次副本。

    Args:
        target: 不能覆盖的文件或目录路径，父目录已经过检查。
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
    with pending_file(target) as pending:
        for path, info in _tree(source):
            destination = pending / path.relative_to(source)
            if stat.S_ISDIR(info.st_mode):
                destination.mkdir()
                continue
            with open_regular_file(path) as reader, destination.open("xb") as writer:
                shutil.copyfileobj(reader, writer, length=1024 * 1024)
                writer.flush()
                os.fsync(writer.fileno())
                if file_version(os.fstat(reader.fileno())) != file_version(info):
                    raise WorkspaceError(409, "复制期间源文件已变化。")


def _delete(source: Path, directory: bool, recursive: bool) -> None:
    if not directory:
        source.unlink()
    elif recursive:
        # 先检查整棵树，发现链接时不应已删掉其他文件。
        for _ in _tree(source):
            pass
        shutil.rmtree(source)
    else:
        try:
            source.rmdir()
        except OSError as exc:
            if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
                raise WorkspaceError(409, "目录非空，请确认递归删除。") from None
            raise


def apply_operation(
    root: Path,
    uploads: Path,
    *,
    action: str,
    path: str,
    destination: str | None = None,
    expected_version: str | None = None,
    recursive: bool = False,
) -> None:
    """在调用方已取得独占访问权的工作区内完成一次磁盘操作。

    Args:
        root: 已鉴权工作目录，沙箱中为 /workspace。
        uploads: 已授权的原件目录，网关和沙箱各自传入实际路径。
        action: mkdir、move、rename、copy 或 delete。
        path: 源文件或新建目录相对于工作区的路径。
        destination: 移动、重命名或复制后的完整相对路径。
        expected_version: 可选的源文件或目录元数据版本。
        recursive: 仅显式确认时才递归删除非空目录。
    """
    with write_errors():
        if action not in ("mkdir", "move", "rename", "copy", "delete") or not isinstance(recursive, bool):
            raise WorkspaceError(422, "文件操作或递归参数无效。")
        if action in ("mkdir", "delete") and destination is not None:
            raise WorkspaceError(422, "此操作无需目标路径。")
        if action == "copy" and file_role(path) == "upload":
            source = _original(root, uploads, path)
        else:
            source = _ordinary(root, path)
        if action == "mkdir":
            _require_absent(source)
            source.mkdir()
            return

        info = safe_stat(source)
        if expected_version is not None and file_version(info) != expected_version:
            raise WorkspaceError(409, "文件或目录已变化，请刷新后重试。")
        directory = stat.S_ISDIR(info.st_mode)
        if action == "delete":
            _delete(source, directory, recursive)
            return

        if not destination:
            raise WorkspaceError(422, "请指定目标路径。")
        target = _ordinary(root, destination)
        if action == "rename" and source.parent != target.parent:
            raise WorkspaceError(422, "重命名不能改变父目录，请使用移动。")
        if directory and target.parent.resolve().is_relative_to(source.resolve()):
            raise WorkspaceError(409, "不能将目录放入自身或子目录。")
        if action == "copy":
            _copy(source, target)
        else:
            _require_absent(target)
            if directory:
                for _ in _tree(source):
                    pass
            source.rename(target)
