"""Coordinate the file gateway with raw bind-mount writers on the same Linux host."""
import os
from contextlib import contextmanager
from pathlib import Path

from .contracts import WorkspaceError


def lease_paths(root, owner, project):
    directory = root / ".leases"
    directory.mkdir(mode=0o700, exist_ok=True)
    lock = directory / f"{owner}.{project}"
    return lock, lock.with_suffix(lock.suffix + ".busy")


@contextmanager
def gateway_lock(root: Path, owner, project, thread_lock, shared_storage, removing=False):
    with thread_lock:
        if not shared_storage:
            yield
            return
        import fcntl
        if not os.path.ismount(root):
            raise WorkspaceError(503, "工作区挂载不可用。")
        lock, busy = lease_paths(root, owner, project)
        with lock.open("a+b") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise WorkspaceError(409, "当前项目沙箱正在使用工作区。") from None
            if busy.exists() or (removing and any(lock.parent.glob(lock.name + '.job.*'))):
                raise WorkspaceError(409, "当前项目沙箱正在使用工作区。")
            yield
