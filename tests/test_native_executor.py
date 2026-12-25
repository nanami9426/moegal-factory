"""验证 PowerShell、MCP 各自的运行名额和共同的持久化边界。"""

import asyncio
import unittest
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from filesystem_service.contracts import TextFile, WorkspaceError
from moegal_factory.config import Native
from moegal_factory.jobs.executors import ExecutorSnapshot, JobRejected, JobRequest
from moegal_factory.jobs.mcp import MCPExecutor
from moegal_factory.jobs.native import NativeExecutor
from moegal_factory.jobs.results import TaskResult, publish
from moegal_factory.jobs.windows import WindowsCommands
from moegal_factory.mcp.config import MCPServerConfig


class NativeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.job = JobRequest(
            str(uuid4()), str(uuid4()), str(uuid4()), str(uuid4()),
            "windows.shell", "测试", {"command": "Get-Location"},
        )
        self.windows = Mock(spec=WindowsCommands)
        self.windows.execute.return_value = {"status": "completed", "stdout": "OK"}
        self.executor = NativeExecutor(Native(timeout_seconds=30), windows=self.windows)
        self.addAsyncCleanup(self.executor.close)

    async def test_windows_commands_support_ordinary_chats_for_each_account(self) -> None:
        self.assertEqual(self.executor.kinds, ("windows.shell",))
        self.assertEqual(NativeExecutor(Native()).kinds, ())
        for owner in (self.job.owner, str(uuid4())):
            job = replace(self.job, id=str(uuid4()), owner=owner, session_id=str(uuid4()), project=None)
            await self.executor.submit(job)
            self.windows.execute.assert_not_called()
            self.executor.committed(job.id, "running")
            await asyncio.sleep(0)
            self.assertEqual((await self.executor.status(job))["state"], "completed")
            self.assertEqual(self.windows.execute.await_args.args, (owner, job.session_id, None, "Get-Location"))
            self.assertEqual(self.windows.execute.await_args.kwargs["timeout"], 30)
            self.executor.committed(job.id, "completed")
            self.windows.execute.reset_mock()

    async def test_invalid_commands_and_ids_do_not_start(self) -> None:
        for command in (None, "", " \t ", "a\x00b", "x" * 8193):
            with self.subTest(command=command), self.assertRaises(JobRejected):
                await self.executor.submit(replace(self.job, payload={"command": command}))
        with self.assertRaises(JobRejected):
            await self.executor.submit(replace(self.job, session_id="invalid"))
        self.windows.execute.assert_not_called()

    async def test_removed_programs_never_execute_and_keep_historical_logs(self) -> None:
        old = replace(self.job, kind="test.legacy")
        self.assertFalse(self.executor.allows(old.kind, old.owner, old.project))
        self.assertEqual((await self.executor.submit(old))["state"], "interrupted")
        for state in ("queued", "running"):
            job = replace(old, previous=ExecutorSnapshot(state=state))
            self.assertEqual((await self.executor.status(job))["state"], "interrupted")
        self.windows.execute.assert_not_called()
        history = ExecutorSnapshot(state="completed", started=1, finished=2, result={"message": "历史结果"})
        job = replace(old, previous=history)
        page = await self.executor.logs(job, after=2, recent=False, terminal=True)
        self.assertEqual(page["entries"][0]["content"], "历史结果\n")
        history.log_tail = [{"seq": 5, "content": "原始日志"}]
        page = await self.executor.logs(job, after=0, recent=False, terminal=True)
        self.assertEqual(page, {"entries": history.log_tail, "truncated": True})


class MCPExecutorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.job = JobRequest(
            str(uuid4()), str(uuid4()), str(uuid4()), str(uuid4()), "mcp.demo.echo", "测试", {"text": "开始"},
        )
        self.config = MCPServerConfig(
            environment="sandbox", transport="streamable_http", url="https://server.test/mcp",
            background_tools=("echo", "other"), max_concurrency=1,
        )
        self.uploads = Mock()
        self.executor = MCPExecutor("demo", self.config, self.uploads)
        self.addAsyncCleanup(self.executor.close)
        self.call = self.enterContext(patch(
            "moegal_factory.jobs.mcp.execute_background", return_value=TaskResult(result={"ok": True}),
        ))

    async def start(self) -> None:
        self.assertEqual((await self.executor.submit(self.job))["state"], "running")
        self.executor.committed(self.job.id, "running")
        await asyncio.sleep(0)

    async def test_only_registered_tools_start_once_after_commit(self) -> None:
        self.assertEqual(self.executor.kinds, ("mcp.demo.echo", "mcp.demo.other"))
        for kind in ("shell", "windows.shell", "mcp.demo.extra", "mcp.other.echo"):
            self.assertFalse(self.executor.allows(kind, self.job.owner, self.job.project))
        with self.assertRaises(JobRejected):
            await self.executor.submit(replace(self.job, session_id="invalid"))
        first = await self.executor.submit(self.job)
        self.assertEqual(await self.executor.submit(self.job), first)
        await asyncio.sleep(0)
        self.call.assert_not_called()
        self.executor.committed(self.job.id, "running")
        self.executor.committed(self.job.id, "running")
        await asyncio.sleep(0)
        status = await self.executor.status(self.job)
        self.assertEqual(status["result"], {"ok": True})
        self.assertEqual(await self.executor.status(self.job), status)
        self.call.assert_awaited_once()
        self.assertEqual(self.call.await_args.args, ("demo", self.config, self.uploads, self.job))
        # 同一服务不同工具共用名额，其他服务不受影响。
        queued = replace(self.job, id=str(uuid4()), kind="mcp.demo.other")
        queued = replace(queued, previous=ExecutorSnapshot.model_validate(await self.executor.submit(queued)))
        self.assertEqual(queued.previous.state, "queued")
        other = MCPExecutor("second", self.config, self.uploads)
        self.addAsyncCleanup(other.close)
        response = await other.submit(replace(self.job, id=str(uuid4()), kind="mcp.second.echo"))
        self.assertEqual(response["state"], "running")
        self.assertEqual(await self.executor.cancel(self.job, discard=False, submitting=False), status)
        self.executor.committed(self.job.id, "completed")
        self.assertEqual((await self.executor.status(queued))["state"], "running")

    async def test_progress_and_log_limits_survive_cancellation(self) -> None:
        self.call.side_effect = self._wait
        await self.start()
        progress = self.call.await_args.kwargs["on_progress"]
        log = self.call.await_args.kwargs["on_log"]
        progress(0.5, 2, "读取")
        current = await self.executor.status(self.job)
        self.assertEqual(current["progress"], 25)
        self.assertNotIn("stage", current)
        progress(3, None, "准备模型")
        current = await self.executor.status(self.job)
        self.assertNotIn("progress", current)
        self.assertIn("准备模型", current["log_tail"][-1]["content"])
        progress(1.0, 5.0, "处理\x00\ud800" * 500)
        for done, total in ((2, 0), (6, 5), (1, 2**53), (float("nan"), 1), (1, float("inf")), (True, 2)):
            progress(done, total, "忽略无效通知")
        for i in range(20):
            log("stdout", f"第 {i} 条日志")
        log("stderr", "\x00\ud800" * 6000)
        log("unknown", "忽略")
        page = await self.executor.logs(self.job, after=0, recent=False, terminal=False)
        self.assertTrue(page["truncated"])
        self.assertEqual(len(page["entries"]), 16)
        self.assertEqual(len(page["entries"][-1]["content"]), 8192)
        result = await self.executor.cancel(self.job, discard=False, submitting=False)
        self.assertEqual(result["state"], "cancelled")
        self.assertEqual(result["progress"], 20)
        self.assertEqual(len(result["stage"]["name"]), 128)
        self.assertNotIn("\x00", result["stage"]["name"])
        self.assertNotIn("\x00", page["entries"][-1]["content"])
        history = ExecutorSnapshot.model_validate(result)
        history.model_dump_json()
        self.executor.committed(self.job.id, "cancelled")
        job = replace(self.job, previous=history)
        restored = await self.executor.logs(job, after=page["entries"][-2]["seq"], recent=False, terminal=True)
        self.assertEqual(restored, {"truncated": False, "entries": page["entries"][-1:]})

    @staticmethod
    async def _wait(*args: Any, **kwargs: Any) -> None:
        await asyncio.Event().wait()

    async def test_deadline_cancels_invocation_and_waits_for_cleanup(self) -> None:
        cleaned = asyncio.Event()

        async def wait(*args: Any, **kwargs: Any) -> None:
            try:
                await self._wait()
            finally:
                await asyncio.sleep(0)
                cleaned.set()

        self.config.timeout_seconds = 0.03
        self.call.side_effect = wait
        await self.start()
        async with asyncio.timeout(2):
            while (status := await self.executor.status(self.job))["state"] == "running":
                await asyncio.sleep(0.01)
        self.assertEqual(status["state"], "timed_out")
        self.assertTrue(cleaned.is_set())

    async def test_shutdown_interrupts_inflight_work_but_recovers_queue(self) -> None:
        self.call.side_effect = self._wait
        await self.start()
        second = replace(self.job, id=str(uuid4()))
        snapshot = ExecutorSnapshot.model_validate(await self.executor.submit(second))
        self.assertEqual(snapshot.state, "queued")
        await self.executor.close()
        self.assertEqual((await self.executor.status(self.job))["state"], "interrupted")
        self.assertEqual((await self.executor.status(replace(second, previous=snapshot)))["state"], "running")
        self.call.assert_awaited_once()

    async def test_execution_errors_do_not_expose_side_effects_or_credentials(self) -> None:
        for error, category in (
            (FileNotFoundError("secret"), "dependency"),
            (WorkspaceError(409, "文件已改变"), "input"),
            (RuntimeError("secret"), "execution"),
        ):
            with self.subTest(category=category):
                self.call.side_effect = error
                await self.start()
                status = await self.executor.status(self.job)
                self.assertEqual(status["state"], "failed")
                self.assertEqual(status["result"]["error_type"], category)
                self.assertNotIn("secret", str(status))
                self.executor.committed(self.job.id, "failed")
        self.call.side_effect = None
        for bad in ({"outputs": [{"path": "fake.glb"}]}, {"artifacts": []}, {"error_type": "input"}):
            self.call.return_value = TaskResult(result=bad, outputs=[{"path": "incomplete"}])
            await self.start()
            status = await self.executor.status(self.job)
            self.assertEqual(status["state"], "failed")
            self.assertNotIn("outputs", status)
            self.assertNotIn("outputs", status["result"])
            self.assertNotIn("artifacts", status["result"])
            self.executor.committed(self.job.id, "failed")

    async def test_all_executors_share_the_project_output_contract(self) -> None:
        output = ExecutorSnapshot.model_validate({
            "state": "completed", "result": {"ok": True},
            "artifacts": [{"name": "out.txt", "content": "original"}],
        })
        self.assertIsInstance(output, TaskResult)
        path = f"artifacts/{self.job.id}/out.txt"
        files = Mock(write_file=AsyncMock(side_effect=WorkspaceError(409, "已存在")), read_file=AsyncMock())
        workspaces = Mock(open=AsyncMock(return_value=files))
        args = (workspaces, self.job.owner, self.job.project, self.job.id, output)
        files.read_file.return_value = TextFile(path=path, version="v1", content="original")
        replay = await publish(*args)
        self.assertEqual(replay["artifacts"], [{"path": path, "version": "v1"}])
        files.read_file.return_value = TextFile(path=path, version="v2", content="用户修改")
        conflict = await publish(*args)
        self.assertIn("artifact_error", conflict)
        self.assertEqual(conflict["artifacts"], [])
        self.assertTrue(conflict["ok"])
        for call in files.write_file.await_args_list:
            self.assertIsNone(call.kwargs["expected_version"])
