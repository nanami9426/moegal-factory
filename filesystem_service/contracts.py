import hashlib
import mimetypes
import os
import stat
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field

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
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status


class DirectoryEntry(BaseModel):
    name: str
    kind: Literal["directory", "file"]


class FilePermissions(BaseModel, serialize_by_alias=True):
    """当前账号在工作区面板上可以执行的操作。"""

    read: bool = True
    download: bool
    rename: bool
    move: bool
    can_copy: bool = Field(alias="copy")
    delete: bool
    create: bool


class FileInfo(DirectoryEntry):
    path: str
    role: FileRole
    size: int | None
    version: str
    modified_at: datetime
    media_type: str | None
    permissions: FilePermissions


class FileOperation(BaseModel, extra="forbid"):
    """单次操作使用完整的工作区相对路径，默认不递归删除、不覆盖目标。"""

    action: Literal["mkdir", "move", "rename", "copy", "delete"]
    path: str
    destination: str | None = None
    expected_version: str | None = None
    recursive: bool = False


def file_version(info: os.stat_result) -> str:
    """根据文件标识、大小和时间判断变化，无需扫描整个高模。

    Args:
        info: 已校验路径或已打开句柄的文件状态。文本编辑仍单独核对正文摘要。
    """
    # Windows 的句柄和路径查询对 ctime 的定义不同，二者必须产生同一版本。
    fields = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    if os.name != "nt":
        fields = (*fields, info.st_ctime_ns)
    return hashlib.blake2b(repr(fields).encode("ascii"), digest_size=16).hexdigest()


def make_file_info(path: str, info: os.stat_result) -> FileInfo:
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
    return FileInfo(
        path=path, name=name, role=role, kind="directory" if directory else "file",
        size=None if directory else info.st_size, version=file_version(info),
        modified_at=datetime.fromtimestamp(info.st_mtime, UTC),
        media_type=None if directory else media or "application/octet-stream",
        permissions=FilePermissions(
            download=not directory, create=directory and regular, rename=regular, move=regular,
            copy=regular or (role == "upload" and not directory), delete=regular,
        ),
    )


class FileVersion(BaseModel):
    path: str
    version: str


class TextFile(FileVersion):
    content: str


