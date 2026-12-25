"""本机后台命令仅通过 PowerShell 执行。"""

from ..config import Native
from ..environment import WINDOWS_COMMAND
from .executors import JobRequest
from .managed import ManagedExecutor, ManagedRun
from .windows import WindowsCommands


class NativeExecutor(ManagedExecutor):
    """管理 Windows 命令，保留旧本机任务的历史查询。

    Args:
        config: 本机命令的并发上限和运行时限。
        windows: Windows 命令运行器，不可用时只查询历史。
    """

    def __init__(self, config: Native, *, windows: WindowsCommands | None = None) -> None:
        super().__init__("native", (WINDOWS_COMMAND,) if windows else (), config.max_concurrency)
        self.windows = windows
        self.timeout_seconds = config.timeout_seconds

    def _validate(self, job: JobRequest) -> None:
        super()._validate(job)
        command = job.payload.get("command")
        if not isinstance(command, str) or not command.strip() or "\x00" in command or len(command) > 8192:
            raise ValueError

    async def execute(self, run: ManagedRun) -> dict:
        job = run.job
        assert self.windows is not None
        result = await self.windows.execute(
            job.owner, job.session_id, job.project, job.payload["command"],
            timeout=self.timeout_seconds, on_output=run.output,
        )
        return run.finish(result["status"], result)

    async def logs(
        self,
        job: JobRequest,
        *,
        after: int,
        recent: bool,
        terminal: bool,
    ) -> dict:
        """升级前尚未保存日志尾部的本机程序，继续按时间展示阶段日志。"""
        snapshot = job.previous
        if job.kind == WINDOWS_COMMAND or not snapshot or snapshot.log_tail:
            return await super().logs(job, after=after, recent=recent, terminal=terminal)
        events = [
            (snapshot.created, "已进入本机队列。"),
            (snapshot.started, "开始执行本机任务。"),
            (snapshot.finished, (snapshot.result or {}).get("message", "本机任务完成。")),
        ]
        entries = [
            {"seq": seq, "at": at, "stream": "stdout", "content": f"{content}\n"}
            for seq, (at, content) in enumerate(events, 1) if at and seq > after
        ]
        return {"entries": entries, "truncated": False}
