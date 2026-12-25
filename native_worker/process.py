"""PowerShell 与本机专用程序共用的进程回收逻辑，不提供沙箱隔离。"""

import os
import signal
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress

from anyio.abc import Process


@contextmanager
def process_tree(process: Process) -> Iterator[None]:
    """父进程退出或任务取消时回收整个进程树。

    Args:
        process: 已启动、尚未发送任务参数的进程。POSIX 下必须以独立会话启动。
    """
    if sys.platform != "win32":
        try:
            yield
        finally:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
        return

    # 作业对象绑定前不给子进程发送任务参数。
    import win32api
    import win32con
    import win32job

    job = win32job.CreateJobObject(None, "")
    try:
        info = win32job.JobObjectExtendedLimitInformation
        limits = win32job.QueryInformationJobObject(job, info)
        limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, info, limits)
        handle = win32api.OpenProcess(
            win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, process.pid,
        )
        try:
            win32job.AssignProcessToJobObject(job, handle)
        finally:
            handle.Close()
        yield
    finally:
        job.Close()
