"""Coordinate the file gateway with raw bind-mount writers on the same Linux host."""
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from uuid import UUID

from .contracts import WorkspaceError


def lease_paths(root, owner, project):
    directory = root / ".leases"
    directory.mkdir(mode=0o700, exist_ok=True)
    lock = directory / f"{owner}.{project}"
    return lock, lock.with_suffix(lock.suffix + ".busy")


@contextmanager
def gateway_lock(
    root: Path,
    owner: str,
    project: UUID,
    thread_lock: Lock,
    shared_storage: bool,
    removing: bool = False,
    *,
    volume: Path | None = None,
) -> Iterator[None]:
    """与沙箱共用所在工作区的租约，删除时还需等后台任务退出。

    Args:
        root: 保存租约的工作区根目录。
        owner: 账号编号。
        project: 项目或普通聊天编号。
        thread_lock: 当前网关进程内的互斥锁。
        shared_storage: 是否启用沙箱共享卷。
        removing: 是否要删除工作区。
        volume: 实际挂载点。普通聊天的租约位于卷内的 .sessions 子目录。
    """
    with thread_lock:
        if not shared_storage:
            yield
            return
        if not os.path.ismount(volume or root):
            raise WorkspaceError(503, "工作区挂载不可用。")
        import fcntl
        lock, busy = lease_paths(root, owner, project)
        with lock.open("a+b") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise WorkspaceError(409, "当前沙箱正在使用工作区。") from None
            if busy.exists() or (removing and any(lock.parent.glob(lock.name + '.job.*'))):
                raise WorkspaceError(409, "当前沙箱正在使用工作区。")
            yield
