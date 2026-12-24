"""网关和前台沙箱共用的磁盘操作。容器只安装标准库，权限范围和锁由调用方绑定。"""

import hashlib
import mimetypes
import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

MAX_TEXT_BYTES = 256 * 1024
Kind = Literal["project", "session"]
FileRole = Literal["regular", "upload", "memory"]


def file_role(path: str) -> FileRole:
    """按工作区根目录的保留名称区分文件用途，不代替相对路径校验。

    Args:
        path: 使用 / 分隔的工作区相对路径，空字符串表示根目录。
    """
    first = path.partition("/")[0].casefold()
    if first == "user_upload":
        return "upload"
    if first == "memory":
        return "memory"
    return "regular"


class WorkspaceError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status


@contextmanager
def file_errors() -> Iterator[None]:
    try:
        yield
    except FileNotFoundError:
        raise WorkspaceError(404, "文件或目录不存在。") from None
    except (NotADirectoryError, IsADirectoryError, FileExistsError):
        raise WorkspaceError(409, "路径类型不匹配。") from None
    except OSError:
        raise WorkspaceError(503, "暂时无法访问工作区文件。") from None


def safe_stat(path: Path) -> os.stat_result:
    info = path.lstat()
    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if stat.S_ISLNK(info.st_mode) or reparse or (stat.S_ISREG(info.st_mode) and info.st_nlink > 1):
        raise WorkspaceError(403, "工作区不支持链接文件。")
    if not stat.S_ISREG(info.st_mode) and not stat.S_ISDIR(info.st_mode):
        raise WorkspaceError(403, "工作区只支持普通文件和目录。")
    return info


def path_parts(path: str, allow_root: bool) -> list[str]:
    if allow_root and path in {"", "."}:
        return []
    parts = path.split("/")
    for part in parts:
        stem = part.split(".")[0].rstrip().upper()
        reserved = stem in {"CON", "NUL", "PRN", "AUX", "CONIN$", "CONOUT$"} or (
            len(stem) == 4 and stem[:3] in {"COM", "LPT"} and stem[3] in "0123456789¹²³")
        if (not part or part.endswith((".", " ")) or reserved
                or any(c in '\\:<>"|?*' or ord(c) < 32 for c in part)):
            raise WorkspaceError(422, "请输入工作区内的相对路径，子目录之间使用 /。")
    return parts


def read_text_bytes(target: Path) -> tuple[bytes, str]:
    if not stat.S_ISREG(safe_stat(target).st_mode):
        raise WorkspaceError(422, "请选择文本文件。")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(target, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise WorkspaceError(403, "工作区只支持普通文件。")
        data = stream.read(MAX_TEXT_BYTES + 1)
    if len(data) > MAX_TEXT_BYTES:
        raise WorkspaceError(413, "文本文件上限为 256 KiB。")
    try:
        content = data.decode("utf-8")
        if "\x00" not in content:
            return data, content
    except UnicodeDecodeError:
        pass
    raise WorkspaceError(415, "仅支持 UTF-8 文本文件。")


def file_version(info: os.stat_result) -> str:
    """根据文件标识、大小和时间判断变化，无需扫描整个高模。

    Args:
        info: 已校验路径或已打开句柄的文件状态。文本编辑仍单独核对正文摘要。
    """
    identity = (info.st_ino, info.st_size, info.st_mtime_ns)
    if os.name == "nt":
        # Windows 的路径和句柄查询对 ctime 的定义不同。
        fields = (info.st_dev, *identity)
    else:
        # 云端工作区固定在同一卷。gVisor 另行分配设备号，挂载前后仍须认出同一文件。
        fields = (*identity, info.st_ctime_ns)
    return hashlib.blake2b(repr(fields).encode("ascii"), digest_size=16).hexdigest()


def file_metadata(path: str, info: os.stat_result) -> dict:
    """从一次文件系统查询生成面板信息，不读取文件内容。

    Args:
        path: 已校验的工作区相对路径。
        info: 该路径的文件状态。
    """
    role = file_role(path)
    regular = role == "regular"
    directory = stat.S_ISDIR(info.st_mode)
    name = path.rsplit("/", 1)[-1]
    media = mimetypes.guess_type(name, strict=False)[0]
    return dict(
        path=path, name=name, role=role, kind="directory" if directory else "file",
        size=None if directory else info.st_size, version=file_version(info),
        modified_at=datetime.fromtimestamp(info.st_mtime, UTC).isoformat(),
        media_type=None if directory else media or "application/octet-stream",
        permissions=dict(
            download=not directory, create=directory and regular, rename=regular, move=regular,
            copy=regular or (role == "upload" and not directory), delete=regular,
        ),
    )


@contextmanager
def anchored_target(root: Path, parts: list[str], *, make_parents: bool = False) -> Iterator[Path]:
    """逐层打开 Linux 目录，临时文件和最终替换固定在同一个父目录下。

    Args:
        root: 已绑定的工作区目录。
        parts: 经 path_parts 验证的相对路径分量，空列表表示根目录。
        make_parents: 首次写入时允许创建父目录。
    """
    if not parts:
        yield root
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for name in parts[:-1]:
            if make_parents:
                try:
                    os.mkdir(name, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield Path("/proc/self/fd") / str(fd) / parts[-1]
    finally:
        os.close(fd)


def directory_entries(directory: Path) -> list[dict[str, str]]:
    """列出安全的直接子项。目录之外的原件和记忆可见性由调用方处理。"""
    entries = []
    for child in directory.iterdir():
        try:
            child.name.encode("utf-8")
            info = safe_stat(child)
        except (UnicodeError, WorkspaceError, FileNotFoundError):
            continue
        entries.append(dict(name=child.name, kind="directory" if stat.S_ISDIR(info.st_mode) else "file"))
    return sorted(entries, key=lambda entry: (entry["kind"], entry["name"].casefold()))


def text_version(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def text_bytes(content: str) -> bytes:
    try:
        data = content.encode("utf-8")
    except UnicodeEncodeError:
        raise WorkspaceError(422, "文本包含无效字符。") from None
    if b"\x00" in data:
        raise WorkspaceError(415, "仅支持 UTF-8 文本文件。")
    if len(data) > MAX_TEXT_BYTES:
        raise WorkspaceError(413, "文本文件上限为 256 KiB。")
    return data


def write_text_file(target: Path, data: bytes, expected_version: str | None) -> str:
    """校验旧版本，将 UTF-8 正文原子替换到目标并返回新版本。

    Args:
        target: 已确认可写且父目录已固定的目标。
        data: 已经 text_bytes 校验的完整正文。
        expected_version: 上次读取的正文版本。新建文件时必须为空。
    """
    try:
        safe_stat(target)
    except FileNotFoundError:
        current = None
    else:
        if expected_version is None:
            raise WorkspaceError(409, "同名文件已存在，请先读取。")
        raw, _ = read_text_bytes(target)
        current = text_version(raw)
    if current != expected_version:
        raise WorkspaceError(409, "文件版本已变更，请重新读取。")
    temp = tempfile.NamedTemporaryFile(dir=target.parent, delete=False)
    try:
        with temp:
            temp.write(data)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp.name, target)
    finally:
        Path(temp.name).unlink(missing_ok=True)
    return text_version(data)


def delete_memory(target: Path, expected_version: str) -> None:
    """仅当记忆内容与调用方已读版本相同时才删除。"""
    raw, _ = read_text_bytes(target)
    if text_version(raw) != expected_version:
        raise WorkspaceError(409, "记忆文件版本已变更，请重新读取。")
    target.unlink()
