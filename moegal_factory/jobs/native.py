"""本机执行器。排队和终态复用 JobQueue，只有获准运行的任务占本机名额。"""

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from uuid import UUID

from native_worker.runner import NativeWorker

from ..config import Native
from ..environment import WINDOWS_COMMAND
from .executors import JobRejected, JobRequest
from .results import TaskResult
from .windows import WindowsCommands

logger = logging.getLogger(__name__)


@dataclass
class _Run:
    """预留名额与进程的生命周期分开，数据库确认后才启动。"""

    job: JobRequest
    data: bytes
    snapshot: dict
    task: asyncio.Task[dict] | None = None
    logs: deque[dict] = field(default_factory=lambda: deque(maxlen=16))

    def output(self, stream: str, content: str) -> None:
        seq = self.logs[-1]["seq"] + 1 if self.logs else 1
        self.logs.append({"seq": seq, "at": time.time(), "stream": stream, "content": content})


def _finish(snapshot: dict, state: str, result: dict) -> dict:
    return {**snapshot, "state": state, "finished": time.time(), "result": result}


class NativeExecutor:
    """管理 Windows 命令和已登记的本机专用任务。

    Args:
        config: 本机并发和超时配置。
        worker: 执行已登记程序的进程管理器。
        windows: 可用时提供 PowerShell 命令运行能力。
    """

    def __init__(self, config: Native, worker: NativeWorker, *, windows: WindowsCommands | None = None) -> None:
        self.config = config
        self.worker = worker
        self.windows = windows
        self._runs: dict[str, _Run] = {}

    @property
    def kinds(self) -> tuple[str, ...]:
        return (*self.worker.kinds, WINDOWS_COMMAND) if self.windows else self.worker.kinds

    def allows(self, kind: str, owner: str, project: str | None) -> bool:
        if kind == WINDOWS_COMMAND:
            return self.windows is not None
        return bool(project) and kind in self.worker.kinds

    async def submit(self, job: JobRequest) -> dict:
        """只预留名额，数据库确认 running 后才允许进程启动。

        Args:
            job: 新提交或从持久化队列恢复的本机任务。
        """
        try:
            if not self.allows(job.kind, job.owner, job.project):
                raise ValueError
            for item in (job.id, job.owner, job.project or job.session_id):
                if not isinstance(item, str) or str(UUID(item)) != item:
                    raise ValueError
            if job.kind == WINDOWS_COMMAND:
                command = job.payload.get("command")
                if not isinstance(command, str) or not command.strip() or "\x00" in command or len(command) > 8192:
                    raise ValueError
                data = b""
            else:
                data = self.worker.prepare(job.kind, job.payload)
        except ValueError:
            raise JobRejected({"phase": "submit", "message": "不允许执行该本机任务或参数无效。"}) from None
        if run := self._runs.get(job.id):
            return run.snapshot
        now = time.time()
        snapshot = {"id": job.id, "created": now, "queued": False}
        if job.previous:
            snapshot.update(job.previous.model_dump(exclude_unset=True))
        if len(self._runs) >= self.config.max_concurrency:
            return {**snapshot, "state": "queued", "queued": True}
        snapshot.update(state="running", admitted=now, started=now)
        self._runs[job.id] = _Run(job, data, snapshot)
        return snapshot

    def committed(self, job_id: str, state: str) -> None:
        """落库成功后启动一次，终态落库后再释放名额和结果。

        Args:
            job_id: 原任务编号。
            state: 队列已确认的持久化状态。
        """
        run = self._runs.get(job_id)
        if run is None:
            return
        if state == "running":
            if run.task is None:
                run.task = asyncio.create_task(self._execute(run), name=f"native:{job_id}")
        elif state != "queued":
            self._runs.pop(job_id)

    async def status(self, job: JobRequest) -> dict:
        if not self.allows(job.kind, job.owner, job.project):
            return self._interrupted(job)
        if job.previous and job.previous.state == "queued":
            return await self.submit(job)
        run = self._runs.get(job.id)
        if run is None or run.task is None:
            # 进程归原 Harness 所有。重启后无法确认副作用，不自动重做。
            return self._interrupted(job)
        return run.task.result() if run.task.done() else run.snapshot

    @staticmethod
    def _interrupted(job: JobRequest) -> dict:
        previous = job.previous.model_dump(exclude_unset=True) if job.previous else {}
        return _finish(previous, "interrupted", {"message": "本机执行已中断，请确认配置并重新提交。"})

    async def _execute(self, run: _Run) -> dict:
        """等待本机进程并把异常转换为可持久化的任务状态。

        Args:
            run: 已获准运行的任务及其初始快照。
        """
        try:
            job = run.job
            if job.kind == WINDOWS_COMMAND:
                assert self.windows is not None
                result = await self.windows.execute(
                    job.owner, job.session_id, job.project, job.payload["command"],
                    timeout=self.config.timeout_seconds, on_output=run.output,
                )
                return {**_finish(run.snapshot, result["status"], result), "log_tail": list(run.logs)}
            async with asyncio.timeout(self.config.timeout_seconds):
                output = await self.worker.run(job.kind, run.data)
            # 校验成功后才交给队列，禁止子进程写入任务编号、权限、状态或任意原始日志。
            reply = TaskResult.model_validate_json(output)
            if reply.result is None or "artifacts" in reply.result:
                raise ValueError("本机任务必须返回结果对象，产物由项目服务登记。")
            return {
                **run.snapshot, "state": "completed", "finished": time.time(),
                **reply.model_dump(exclude_unset=True),
            }
        except TimeoutError:
            return _finish(run.snapshot, "timed_out", {"message": "本机任务超时。"})
        except ValueError:
            reason = "本机程序返回的任务结果不符合约定。"
        except Exception as exc:
            logger.warning("Native Worker 任务 %s 失败 (%s)", run.snapshot["id"], type(exc).__name__)
            reason = "本机 Worker 执行失败，请检查运行环境。"
        return _finish(run.snapshot, "failed", {"message": reason})

    async def cancel(self, job: JobRequest, *, discard: bool, submitting: bool) -> dict:
        """取消运行中的任务。若进程已经完成，保留它的真实终态。

        Args:
            job: 需要停止的原任务。
            discard: 删除会话或项目时丢弃回执。
            submitting: 是否尚未确认提交，本机任务在确认前不会启动进程。
        """
        run = self._runs.get(job.id)
        if run and run.task:
            run.task.cancel()
            await asyncio.gather(run.task, return_exceptions=True)
            if not discard and not run.task.cancelled():
                return run.task.result()
        previous = job.previous.model_dump(exclude_unset=True) if job.previous else {}
        if run and run.logs:
            previous["log_tail"] = list(run.logs)
        return _finish(previous, "cancelled", {"message": "已取消本机任务。"})

    async def logs(
        self,
        job: JobRequest,
        *,
        after: int,
        recent: bool,
        terminal: bool,
    ) -> dict:
        """从持久化时间生成阶段日志，重启后游标和内容保持一致。"""
        entries = []
        snapshot = job.previous
        if job.kind == WINDOWS_COMMAND:
            run = self._runs.get(job.id)
            logs = list(run.logs) if run else (snapshot.log_tail or []) if snapshot else []
            truncated = bool(logs and logs[0]["seq"] > after + 1)
            return {"entries": [entry for entry in logs if entry["seq"] > after], "truncated": truncated}
        if snapshot:
            events = [
                (snapshot.created, "已进入本机队列。"),
                (snapshot.started, "开始执行本机任务。"),
                (snapshot.finished, (snapshot.result or {}).get("message", "本机任务完成。")),
            ]
            for seq, (at, content) in enumerate(events, 1):
                if at and seq > after:
                    entries.append({"seq": seq, "at": at, "stream": "stdout", "content": f"{content}\n"})
        return {"entries": entries, "truncated": False}

    async def close(self) -> None:
        """等待运行中的子进程退出，未获准的任务留在持久化队列中。"""
        tasks = [run.task for run in self._runs.values() if run.task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._runs.clear()
