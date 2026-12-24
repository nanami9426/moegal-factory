import os
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from .disk import FileRole, Kind, WorkspaceError, file_metadata, file_role, file_version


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


def make_file_info(path: str, info: os.stat_result) -> FileInfo:
    return FileInfo.model_validate(file_metadata(path, info))


class FileVersion(BaseModel):
    path: str
    version: str


class TextFile(FileVersion):
    content: str
