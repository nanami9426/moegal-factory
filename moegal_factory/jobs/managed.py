"""由当前 Harness 持有的异步任务。数据库保存排队与执行状态，进程内只保留运行名额。"""

import asyncio
import logging
import time
from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass, field
from uuid import UUID

from filesystem_service.contracts import WorkspaceError

from .executors import JobRejected, JobRequest

logger = logging.getLogger(__name__)


def safe_text(value: str, limit: int) -> str:
    """限制外部日志和阶段名长度，去掉 PostgreSQL JSONB 无法存储的字符。"""
    return value[:limit].replace("\x00", "\ufffd").encode("utf-8", "replace").decode()


def log_page(entries: list[dict], after: int) -> dict:
    """运行时和历史记录共用日志游标，标记被滚动窗口淘汰的日志。"""
    return {
        "entries": [entry for entry in entries if entry["seq"] > after],
        "truncated": bool(entries and entries[0]["seq"] > after + 1),
    }


def _finish(snapshot: dict, state: str, result: dict) -> dict:
    return {**snapshot, "state": state, "finished": time.time(), "result": result}


@dataclass
class ManagedRun:
    """执行器预留的一个名额。数据库确认运行后才会创建协程。

    Args:
        job: 保持提交时的账号、工作区和参数。
        snapshot: 执行中随进度更新的快照。
    """

    job: JobRequest
    snapshot: dict
    task: asyncio.Task[dict] | None = field(default=None, init=False)
    logs: deque[dict] = field(default_factory=lambda: deque(maxlen=16), init=False)

    def output(self, stream: str, content: str) -> None:
        if stream not in ("stdout", "stderr") or not isinstance(content, str) or not content:
            return
        seq = self.logs[-1]["seq"] + 1 if self.logs else 1
        self.logs.append({
            "seq": seq, "at": time.time(), "stream": stream, "content": safe_text(content, 8192),
        })

    def current(self) -> dict:
        return {**self.snapshot, "log_tail": list(self.logs)} if self.logs else self.snapshot.copy()

    def finish(self, state: str, result: dict) -> dict:
        return _finish(self.current(), state, result)

    def failed(self, category: str, message: str) -> dict:
        return self.finish("failed", {"error_type": category, "message": safe_text(message, 1024)})


class ManagedExecutor(ABC):
    """管理 Harness 启动的后台调用。名额按执行器独立计算，排队不计入运行时限。

    Args:
        backend: 持久化的执行器名称，用于区分运行中的协程。
        kinds: 本次启动可接收的任务类型，已移除的类型只允许回查。
        max_concurrency: 同时占用的运行名额上限。
    """

    def __init__(self, backend: str, kinds: tuple[str, ...], max_concurrency: int) -> None:
        self.backend = backend
        self.kinds = kinds
        self.max_concurrency = max_concurrency
        self._runs: dict[str, ManagedRun] = {}

    def allows(self, kind: str, owner: str, project: str | None) -> bool:
        return kind in self.kinds

    def _validate(self, job: JobRequest) -> None:
        ids = [job.id, job.owner, job.session_id]
        if job.project is not None:
            ids.append(job.project)
        for item in ids:
            if not isinstance(item, str) or str(UUID(item)) != item:
                raise ValueError

    async def submit(self, job: JobRequest) -> dict:
        """只预留名额。重启时仍处于提交阶段的旧任务也必须重新核对路由。

        Args:
            job: 新登记或恢复的任务。
        """
        if not self.allows(job.kind, job.owner, job.project):
            return self._interrupted(job)
        try:
            self._validate(job)
        except ValueError:
            raise JobRejected({"phase": "submit", "message": "任务参数无效。"}) from None
        if run := self._runs.get(job.id):
            return run.current()
        now = time.time()
        snapshot = {"id": job.id, "created": now, "queued": False}
        if job.previous:
            snapshot.update(job.previous.model_dump(exclude_unset=True))
        if len(self._runs) >= self.max_concurrency:
            return {**snapshot, "state": "queued", "queued": True}
        snapshot.update(state="running", admitted=now, started=now)
        self._runs[job.id] = ManagedRun(job, snapshot)
        return snapshot.copy()

    def committed(self, job_id: str, state: str) -> None:
        """首次确认 running 后启动，终态落库后释放名额。

        Args:
            job_id: 原任务编号。
            state: 已持久化的状态，可能因轮询而重复确认。
        """
        run = self._runs.get(job_id)
        if run is None:
            return
        if state == "running":
            if run.task is None:
                run.task = asyncio.create_task(self._execute(run), name=f"{self.backend}:{job_id}")
        elif state != "queued":
            self._runs.pop(job_id)

    @staticmethod
    def _interrupted(job: JobRequest) -> dict:
        previous = job.previous.model_dump(exclude_unset=True) if job.previous else {}
        return _finish(previous, "interrupted", {"message": "任务已中断，请确认执行器配置和已有结果，再决定是否重新提交。"})

    async def status(self, job: JobRequest) -> dict:
        if job.previous and job.previous.state == "queued":
            return await self.submit(job)
        run = self._runs.get(job.id)
        if run is None or run.task is None or run.task.cancelled():
            # 已经启动过的调用可能产生副作用。重启后只恢复排队项。
            return self._interrupted(job)
        return run.task.result() if run.task.done() else run.current()

    @abstractmethod
    async def execute(self, run: ManagedRun) -> dict:
        """执行一次已获准运行的任务，返回待持久化的终态快照。"""

    async def _execute(self, run: ManagedRun) -> dict:
        try:
            return await self.execute(run)
        except WorkspaceError as exc:
            return run.failed("input", str(exc))
        except TimeoutError:
            return run.finish("timed_out", {"message": "后台任务超时。"})
        except FileNotFoundError:
            return run.failed("dependency", "找不到执行所需程序，请检查安装路径。")
        except Exception as exc:
            # 网络和进程异常可能携带服务凭证或绝对路径，只记录异常类别。
            logger.warning("执行器 %s 任务 %s 失败 (%s)", self.backend, run.job.id, type(exc).__name__)
            return run.failed("execution", "后台任务执行失败，请检查运行环境和任务日志。")

    async def cancel(self, job: JobRequest, *, discard: bool, submitting: bool) -> dict:
        """等待执行器完成清理。与自然结束并发时保留实际结果。

        Args:
            job: 待取消的任务。
            discard: 删除会话或项目时丢弃回执。
            submitting: 是否尚未确认提交，确认前不会启动协程。
        """
        run = self._runs.get(job.id)
        if run and run.task:
            run.task.cancel()
            await asyncio.gather(run.task, return_exceptions=True)
            if not discard and not run.task.cancelled():
                return run.task.result()
        previous = job.previous.model_dump(exclude_unset=True) if job.previous else {}
        if run:
            previous.update(run.current())
        return _finish(previous, "cancelled", {"message": "已取消后台任务。"})

    async def logs(
        self,
        job: JobRequest,
        *,
        after: int,
        recent: bool,
        terminal: bool,
    ) -> dict:
        run = self._runs.get(job.id)
        if run:
            return log_page(list(run.logs), after)
        tail = job.previous.log_tail if job.previous else None
        return log_page(tail or [], after)

    async def close(self) -> None:
        """关闭时等待已启动的任务释放资源，未启动的记录留在持久化队列中。"""
        tasks = [run.task for run in self._runs.values() if run.task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._runs.clear()
