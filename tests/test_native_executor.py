"""只用测试处理器验证本机进程边界和通用回执，不登记产品工具。"""

import asyncio
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import anyio
from pydantic import ValidationError

from filesystem_service.contracts import TextFile, WorkspaceError
from moegal_factory.config import Native
from moegal_factory.jobs.executors import ExecutorSnapshot, JobRejected, JobRequest
from moegal_factory.jobs.native import NativeExecutor
from moegal_factory.jobs.results import TaskResult, publish
from moegal_factory.jobs.windows import WindowsCommands
from native_worker.runner import MAX_REQUEST, NativeWorker


class NativeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.job = JobRequest(
            str(uuid4()), str(uuid4()), str(uuid4()), str(uuid4()), "test.native", "测试", {},
        )
        program = Path(__file__).resolve().parent / "fixtures" / "native_task.py"
        self.config = Native(
            tasks={self.job.kind: (sys.executable, "-I", "-B", str(program))},
            timeout_seconds=30,
            task_timeouts={self.job.kind: 1},
        )
        self.worker = NativeWorker(self.config.tasks)
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.uploads = Mock()
        self.uploads.workspaces.local_task = AsyncMock(return_value=(Mock(), self.directory))
        self.executor = NativeExecutor(self.config, self.worker, uploads=self.uploads)
        self.addAsyncCleanup(self.executor.close)

    async def test_program_registration_requires_fixed_paths_and_reserves_shells(self) -> None:
        self.assertFalse(Native().tasks)
        for tasks in (
            {"shell": (sys.executable,)}, {"windows.shell": (sys.executable,)},
            {"x": ()}, {"x": ("relative.exe",)},
        ):
            with self.subTest(tasks=tasks), self.assertRaises(ValidationError):
                Native(tasks=tasks)
        for timeouts in ({"other": 1}, {self.job.kind: 0}, {self.job.kind: True}):
            with self.subTest(timeouts=timeouts), self.assertRaises(ValidationError):
                Native(tasks=self.config.tasks, task_timeouts=timeouts)
        settings = Native(tasks=self.config.tasks, task_timeouts={self.job.kind: 7200})
        self.assertEqual(settings.task_timeouts[self.job.kind], 7200)

    async def test_windows_commands_support_ordinary_chats_for_each_account(self) -> None:
        windows = Mock(spec=WindowsCommands)
        windows.execute.return_value = {"status": "completed", "stdout": "OK"}
        executor = NativeExecutor(self.config, self.worker, windows=windows)
        self.addAsyncCleanup(executor.close)
        for owner in (self.job.owner, str(uuid4())):
            job = replace(
                self.job, id=str(uuid4()), owner=owner, session_id=str(uuid4()), project=None,
                kind="windows.shell", payload={"command": "Get-Location"},
            )
            with self.assertRaises(JobRejected):
                await self.executor.submit(job)  # 没有 Windows 运行器时禁止执行。
            await executor.submit(job)
            executor.committed(job.id, "running")
            await asyncio.sleep(0)
            self.assertEqual((await executor.status(job))["state"], "completed")
            self.assertEqual(windows.execute.await_args.args, (owner, job.session_id, None, "Get-Location"))
            executor.committed(job.id, "completed")

    async def test_waits_for_commit_and_does_not_restart_on_duplicate_receipts(self) -> None:
        for change in (
            {"session_id": "invalid"}, {"kind": "shell"}, {"kind": "missing"},
            {"payload": {"data": "a" * MAX_REQUEST}},
        ):
            with self.assertRaises(JobRejected):
                await self.executor.submit(replace(self.job, **change))
        run = AsyncMock(return_value=b'{"result":{"ok":true}}')
        with patch.object(self.worker, "run", run):
            first = await self.executor.submit(self.job)
            self.assertEqual(await self.executor.submit(self.job), first)
            await asyncio.sleep(0)
            run.assert_not_called()
            self.executor.committed(self.job.id, "running")
            self.executor.committed(self.job.id, "running")
            await asyncio.sleep(0)
            status = await self.executor.status(self.job)
            self.assertEqual(status["result"], {"ok": True})
            self.assertEqual(await self.executor.status(self.job), status)
            run.assert_awaited_once()
            self.assertEqual(run.await_args.kwargs["cwd"], self.directory)

    async def test_rejects_invalid_or_forged_receipts(self) -> None:
        for output in (
            b"not-json", b'{"result":{},"state":"completed"}', b'{"result":{"artifacts":[]}}',
            b'{"result":{"bad":"\\u0000"}}', b'{"result":{"bad":NaN}}',
            b'{"result":{},"artifacts":[{"name":"../a","content":"x"}]}',
            b'{"result":{"outputs":[{"path":"fake.glb"}]}}',
            b'{"result":{},"outputs":[{"path":"fake.glb","size":5}]}',
            b'{"result":{},"outputs":[{"path":"fake.glb","role":"bad\\u0000"}]}',
        ):
            with self.subTest(output=output), patch.object(self.worker, "run", return_value=output):
                await self.executor.submit(self.job)
                self.executor.committed(self.job.id, "running")
                await asyncio.sleep(0)
                status = await self.executor.status(self.job)
                self.assertEqual(status["state"], "failed")
                self.assertNotIn("artifacts", status)
                self.executor.committed(self.job.id, "failed")

    async def test_timeout_terminates_a_real_process(self) -> None:
        process = None
        launch = anyio.open_process

        async def capture(*args: Any, **kwargs: Any) -> anyio.abc.Process:
            nonlocal process
            process = await launch(*args, **kwargs)
            return process

        job = replace(self.job, payload={"wait": True})
        with patch.object(anyio, "open_process", capture):
            await self.executor.submit(job)
            self.executor.committed(job.id, "running")
            async with asyncio.timeout(6):
                while (snapshot := await self.executor.status(job))["state"] == "running":
                    await asyncio.sleep(0.02)
        self.assertEqual(snapshot["state"], "timed_out")
        self.assertIsNotNone(process.returncode)

    async def test_dependency_and_process_failures_never_publish_results(self) -> None:
        for error, category in ((FileNotFoundError(), "dependency"), (RuntimeError(), "execution")):
            with self.subTest(category=category), patch.object(self.worker, "run", side_effect=error):
                await self.executor.submit(self.job)
                self.executor.committed(self.job.id, "running")
                await asyncio.sleep(0)
                status = await self.executor.status(self.job)
                self.assertEqual(status["state"], "failed")
                self.assertEqual(status["result"]["error_type"], category)
                self.executor.committed(self.job.id, "failed")
        failure = b'{"result":{"error_type":"input","message":"bad model"},"outputs":[{"path":"incomplete"}]}'
        with patch.object(self.worker, "run", return_value=failure):
            await self.executor.submit(self.job)
            self.executor.committed(self.job.id, "running")
            await asyncio.sleep(0)
            status = await self.executor.status(self.job)
            self.assertEqual(status["state"], "failed")
            self.assertEqual(status["result"], {"error_type": "input", "message": "bad model"})
            self.assertNotIn("outputs", status)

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
