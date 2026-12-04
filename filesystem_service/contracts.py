from typing import Literal

from pydantic import BaseModel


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


