"""File operations for an authorized workspace on application-owned storage."""
import os
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from uuid import UUID

from .locking import gateway_lock
from .contracts import DirectoryEntry, FileVersion, Kind, TextFile, WorkspaceError, file_role
from .disk import (
    MAX_TEXT_BYTES, anchored_target, delete_memory, directory_entries, file_errors,
    path_parts, read_text_bytes, safe_stat, text_bytes, text_version, write_text_file,
)


def upload_folder(root: Path, kind: str, owner, scope) -> Path:
    return root / ".uploads" / kind / str(owner) / str(scope) / "user_upload"


@dataclass(frozen=True)
class WorkspaceFiles:
    """为同一工作区内的文件操作提供路径和权限校验。

    Args:
        root: 项目或普通聊天的命名空间根目录。
        owner: 账号编号。
        workspace_id: 项目或普通聊天编号。
        lock: 本工作区的进程内互斥锁。
        shared_storage: 是否需要与沙箱协调共享卷租约。
        inline_uploads: 上传原件是否直接位于本机工作目录中。
        kind: 工作区归属，普通聊天只通过附件接口读取原件，没有项目记忆。
    """

    root: Path
    owner: str
    workspace_id: UUID
    lock: Lock

    shared_storage: bool = False
    inline_uploads: bool = False
    kind: Kind = "project"

    def locked(self, *, removing=False):
        volume = self.root.parent if self.kind == "session" else self.root
        return gateway_lock(
            self.root, self.owner, self.workspace_id, self.lock, self.shared_storage, removing, volume=volume,
        )

    def check_active(self) -> None:
        """新会话允许尚无工作目录，但已删除的工作区不可重新写入。"""
        if (self.root / ".removed" / self.owner / str(self.workspace_id)).exists():
            raise WorkspaceError(410, "项目已删除。" if self.kind == "project" else "聊天已删除。")

    def _path(self, parts: list[str], *, make_parents: bool = False) -> Path:
        # Shared storage uses this path to open the project root, then walks child paths by directory fd.
        target = self.root
        safe_stat(target)
        self.check_active()
        for component in [self.owner, str(self.workspace_id)]:
            target = target / component
            if not stat.S_ISDIR(safe_stat(target).st_mode):
                raise WorkspaceError(409, "工作区目录不可用。")
        if os.name == "nt" and parts and file_role(parts[0]) == "regular":
            # Windows 也能用 8.3 短名称打开 user_upload。创建子目录前先核对实际目录名。
            first = target / parts[0]
            try:
                safe_stat(first)
            except FileNotFoundError:
                pass
            else:
                if file_role(first.resolve(strict=True).name) != "regular":
                    raise WorkspaceError(403, "不能通过别名访问保留目录。")
        for component in parts[:-1]:
            target = target / component
            if make_parents:
                target.mkdir(exist_ok=True)
            if not stat.S_ISDIR(safe_stat(target).st_mode):
                raise WorkspaceError(409, "父路径必须是目录。")
        return target / parts[-1] if parts else target

    @contextmanager
    def target(self, parts, *, make_parents=False):
        if self.kind == "session" and parts:
            role = file_role(parts[0])
            if role == "memory":
                raise WorkspaceError(403, "普通聊天没有项目记忆。")
            if role == "upload":
                raise WorkspaceError(403, "请使用上传附件接口读取原件。")
        if not self.inline_uploads and parts and parts[0] == "user_upload":
            self._path([])
            folder = upload_folder(self.root, "project", self.owner, self.workspace_id)
            yield folder.joinpath(*parts[1:])
            return
        if not self.shared_storage or not parts:
            yield self._path(parts, make_parents=make_parents)
            return
        with anchored_target(self._path([]), parts, make_parents=make_parents) as target:
            yield target

    @contextmanager
    def open_directory(self, path):
        if not self.shared_storage:
            yield path
            return
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            yield Path("/proc/self/fd") / str(fd)
        finally:
            os.close(fd)

    def list_directory(self, path: str = "") -> list[DirectoryEntry]:
        with self.locked(), file_errors(), self.target(path_parts(path, allow_root=True)) as target:
            if not stat.S_ISDIR(safe_stat(target).st_mode):
                raise WorkspaceError(422, "请选择目录。")
            with self.open_directory(target) as directory:
                entries = [DirectoryEntry(**item) for item in directory_entries(directory)]
                if self.kind == "session":
                    if path in {"", "."}:
                        return [entry for entry in entries if file_role(entry.name) == "regular"]
                    return entries
                folder = upload_folder(self.root, "project", self.owner, self.workspace_id)
                if (not self.inline_uploads and path in {"", "."} and folder.is_dir()
                        and not any(e.name == "user_upload" for e in entries)):
                    entries.insert(0, DirectoryEntry(name="user_upload", kind="directory"))
                return entries

    def read_file(self, path: str) -> TextFile:
        with self.locked(), file_errors(), self.target(path_parts(path, allow_root=False)) as target:
            data, content = read_text_bytes(target)
            return TextFile(path=path, version=text_version(data), content=content)

    def read_image(self, path: str) -> bytes:
        from .images import MAX_SOURCE_BYTES

        parts = path_parts(path, allow_root=False)
        if self.kind == "project" and file_role(path) == "upload":
            raise WorkspaceError(422, "请使用上传附件 ID 读取原件。")
        with self.locked(), file_errors(), self.target(parts) as target:
            if not stat.S_ISREG(safe_stat(target).st_mode):
                raise WorkspaceError(422, "请选择普通文件。")
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(target, flags), "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise WorkspaceError(403, "工作区只支持普通文件。")
                data = stream.read(MAX_SOURCE_BYTES + 1)
            if len(data) > MAX_SOURCE_BYTES:
                raise WorkspaceError(413, "图片原件超过 32 MiB。")
            return data

    def write_file(self, path: str, content: str, expected_version: str | None) -> FileVersion:
        parts = path_parts(path, allow_root=False)
        if file_role(path) == "upload":
            raise WorkspaceError(403, "上传原件只读。")
        data = text_bytes(content)
        with self.locked(), file_errors(), self.target(parts, make_parents=expected_version is None) as target:
            return FileVersion(path=path, version=write_text_file(target, data, expected_version))

    def delete_memory_file(self, path: str, expected_version: str) -> None:
        """删除当前项目的记忆文本文件，避免误删其他会话刚更新的记忆。

        Args:
            path: memory/ 下的项目相对文件路径。
            expected_version: 上次读取正文时返回的 SHA-256 版本。
        """
        parts = path_parts(path, allow_root=False)
        if self.kind != "project" or len(parts) < 2 or parts[0] != "memory":
            raise WorkspaceError(403, "只能删除 memory/ 下的记忆文件。")
        with self.locked(), file_errors(), self.target(parts) as target:
            delete_memory(target, expected_version)
