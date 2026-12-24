from typing import Literal

from pydantic import BaseModel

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


class FileVersion(BaseModel):
    path: str
    version: str


class TextFile(FileVersion):
    content: str


