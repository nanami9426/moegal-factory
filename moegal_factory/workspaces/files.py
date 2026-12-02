"""File operations for an authorized workspace on application-owned storage."""
import hashlib
import os
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

MAX_TEXT_BYTES = 256 * 1024


class WorkspaceError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status


@contextmanager
def file_errors():
    try:
        yield
    except FileNotFoundError:
        raise WorkspaceError(404, "文件或目录不存在。") from None
    except (NotADirectoryError, IsADirectoryError, FileExistsError):
        raise WorkspaceError(409, "路径类型不匹配。") from None
    except OSError:
        raise WorkspaceError(503, "暂时无法访问项目文件。") from None


class DirectoryEntry(BaseModel):
    name: str
    kind: Literal["directory", "file"]


class FileVersion(BaseModel):
    path: str
    version: str


class TextFile(FileVersion):
    content: str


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
            raise WorkspaceError(422, "请输入项目内的相对路径，子目录之间使用 /。")
    return parts


def read_text_bytes(target: Path) -> tuple[bytes, str]:
    if not stat.S_ISREG(safe_stat(target).st_mode):
        raise WorkspaceError(422, "请选择文本文件。")
    with target.open("rb") as stream:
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


@dataclass(frozen=True)
class WorkspaceFiles:
    root: Path
    owner: str
    workspace_id: UUID
    lock: Lock

    def _path(self, parts: list[str], *, make_parents: bool = False) -> Path:
        # Only this service creates entries below root. No tools can create links or rename directories.
        target = self.root
        safe_stat(target)
        for component in [self.owner, str(self.workspace_id)]:
            target = target / component
            if not stat.S_ISDIR(safe_stat(target).st_mode):
                raise WorkspaceError(409, "项目目录不可用。")
        for component in parts[:-1]:
            target = target / component
            if make_parents:
                target.mkdir(exist_ok=True)
            if not stat.S_ISDIR(safe_stat(target).st_mode):
                raise WorkspaceError(409, "父路径必须是目录。")
        return target / parts[-1] if parts else target

    def list_directory(self, path: str = "") -> list[DirectoryEntry]:
        with self.lock, file_errors():
            target = self._path(path_parts(path, allow_root=True))
            if not stat.S_ISDIR(safe_stat(target).st_mode):
                raise WorkspaceError(422, "请选择目录。")
            entries = []
            for child in target.iterdir():
                try:
                    info = safe_stat(child)
                except WorkspaceError:
                    continue
                entries.append(DirectoryEntry(name=child.name, kind="directory" if stat.S_ISDIR(info.st_mode) else "file"))
            return sorted(entries, key=lambda entry: (entry.kind, entry.name.casefold()))

    def read_file(self, path: str) -> TextFile:
        with self.lock, file_errors():
            target = self._path(path_parts(path, allow_root=False))
            data, content = read_text_bytes(target)
            return TextFile(path=path, version=hashlib.sha256(data).hexdigest(), content=content)

    def write_file(self, path: str, content: str, expected_version: str | None) -> FileVersion:
        parts = path_parts(path, allow_root=False)
        try:
            data = content.encode("utf-8")
        except UnicodeEncodeError:
            raise WorkspaceError(422, "文本包含无效字符。") from None
        if b"\x00" in data:
            raise WorkspaceError(415, "仅支持 UTF-8 文本文件。")
        if len(data) > MAX_TEXT_BYTES:
            raise WorkspaceError(413, "文本文件上限为 256 KiB。")
        with self.lock, file_errors():
            target = self._path(parts, make_parents=expected_version is None)
            try:
                safe_stat(target)
            except FileNotFoundError:
                current = None
            else:
                if expected_version is None:
                    raise WorkspaceError(409, "同名文件已存在，请先读取。")
                raw, _ = read_text_bytes(target)
                current = hashlib.sha256(raw).hexdigest()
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
        return FileVersion(path=path, version=hashlib.sha256(data).hexdigest())
