"""在隔离数据库和临时项目里验证本机执行、统一结果和命令路由。"""

import asyncio
import json
import os
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import asyncpg
import httpx
from fastapi import HTTPException

from moegal_factory.app import app
from moegal_factory.chat.jobs import RunJobs
from moegal_factory.config import Model, Native
from moegal_factory.environment import ExecutionEnvironment
from moegal_factory.harness.tools import prepare_tools
from moegal_factory.jobs.executors import JobExecutor
from moegal_factory.jobs.queue import TERMINAL, task_view
from tests.services import TEST_MODEL_ID, test_services

KIND = "test.native"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "native_task.py"


class NativeFlowTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.settings = await self.enterAsyncContext(test_services(model=Model()))
        self.settings.native = Native(
            workspace_root=self.settings.native.workspace_root,
            tasks={KIND: (sys.executable, "-I", "-B", str(FIXTURE))},
        )
        self.enterContext(patch("moegal_factory.app.get_shell_path", return_value="powershell.exe"))
        # 控制状态轮询，避免监视器在重启或取消前抢先处理测试任务。
        self.enterContext(patch("moegal_factory.app.monitor_jobs", return_value=None))
        self.harness = await self.enterAsyncContext(AsyncExitStack())
        await self.harness.enter_async_context(app.router.lifespan_context(app))
        self.assertIsNone(app.state.sessions.sandbox)
        user, _ = await app.state.auth.register("owner", "test-password")
        self.owner, self.key, self.tid = user.id, str(uuid4()), str(uuid4())
        self.projects = {
            location: await app.state.workspaces.create(self.owner, "项目", execution_environment=location)
            for location in ("windows", "sandbox")
        }

    async def jobs(self, environment: ExecutionEnvironment) -> RunJobs:
        """使用当前 Harness 的连接池和文件客户端，同一轮次可跨重启回查。"""
        self.files = await app.state.workspaces.open(self.owner, self.projects[environment].id)
        return RunJobs(
            app.state.sessions.jobs, self.owner, self.key, self.tid, self.files, TEST_MODEL_ID, "测试",
            environment=environment,
        )

    async def terminal(self, job_id: str) -> asyncpg.Record:
        async with asyncio.timeout(15):
            while True:
                row = await app.state.sessions.jobs.sync(job_id)
                self.assertIsNotNone(row)
                if row["state"] in TERMINAL:
                    return row
                await asyncio.sleep(0.05)

    async def test_real_worker_delivers_one_result_to_project_panel_and_agent(self) -> None:
        jobs = await self.jobs("windows")
        payload = {"artifact": True, "text": "中文参数", "numbers": [1, 2]}
        with patch.dict(os.environ, MOEGAL_TEST_SECRET="仅限父进程"):
            job = (await jobs.submit_task(KIND, payload, "测试"))["id"]
            row = await self.terminal(job)
        self.assertEqual((row["backend"], row["kind"], row["command"]), ("native", KIND, ""))
        self.assertEqual(json.loads(row["payload"]), payload)
        self.assertEqual(row["state"], "completed", row["snapshot"])
        receipt = await jobs.get_task_result(job)
        self.assertEqual(receipt["execution_environment"], "windows")
        result = receipt["result"]
        self.assertNotEqual(result["pid"], os.getpid())
        self.assertEqual(result["input"], payload)
        self.assertEqual(result["args"], [])
        self.assertFalse(result["inherited_secret"])
        self.assertEqual(task_view(row)["result"], result)
        self.assertEqual(task_view(row)["execution_environment"], "windows")
        self.assertNotIn("payload", task_view(row))
        self.assertEqual((await jobs.search_tasks(state="completed"))["items"][0]["id"], job)

        artifact, = result["artifacts"]
        self.assertEqual(artifact["path"], f"artifacts/{job}/answer.txt")
        saved = await self.files.read_file(artifact["path"])
        self.assertEqual((saved.content, saved.version), ("测试产物", artifact["version"]))
        self.assertNotIn("content", artifact)
        self.assertNotIn("artifacts", json.loads(row["snapshot"]))
        entries = (await jobs.get_task_result(job, log_after=0))["entries"]
        self.assertTrue(entries)
        tail = await jobs.get_task_result(job, log_after=entries[-1]["seq"])
        self.assertEqual(tail["entries"], [])

    async def test_cancel_releases_slot_and_only_declared_successes_create_artifacts(self) -> None:
        jobs = await self.jobs("windows")
        slow = (await jobs.submit_task(KIND, {"wait": True, "artifact": True}, "等待"))["id"]
        next_job = (await jobs.submit_task(KIND, {}, "下一项"))["id"]
        self.assertEqual((await jobs.queue.sync(next_job))["state"], "queued")
        cancelled = await jobs.queue.cancel(self.owner, self.key, slow)
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertTrue(cancelled["ended_by_user"])
        self.assertEqual((await self.terminal(next_job))["state"], "completed")
        self.assertNotIn("artifacts", [entry.name for entry in await self.files.list_directory()])

    async def test_agent_can_cancel_queued_and_running_native_tasks(self) -> None:
        jobs = await self.jobs("windows")
        running = (await jobs.submit_task(KIND, {"wait": True}, "正在运行"))["id"]
        queued = (await jobs.submit_task(KIND, {}, "等待执行"))["id"]
        self.assertEqual((await jobs.get_task_result(queued))["state"], "queued")
        self.assertEqual((await jobs.cancel_task(queued))["state"], "cancelled")
        self.assertEqual((await jobs.get_task_result(running))["state"], "running")
        receipt = await jobs.cancel_task(running)
        self.assertEqual((receipt["state"], receipt["ended_by"]), ("cancelled", "agent"))
        self.assertFalse(receipt["ended_by_user"])
        await jobs.queue.poll()
        self.assertEqual((await jobs.get_task_result(queued))["state"], "cancelled")

    async def test_other_registered_executors_share_the_result_path(self) -> None:
        # 仅模拟适配器回执，验证调度器和项目文件服务都不依赖本机进程。
        jobs = await self.jobs("sandbox")
        for backend in ("remote", "api"):
            kind = f"test.{backend}"
            adapter = AsyncMock(spec=JobExecutor)
            adapter.submit.return_value = {
                "state": "completed", "result": {"source": backend},
                "artifacts": [{"name": "out.txt", "content": backend}],
            }
            jobs.queue.executors.register(backend, adapter, kinds=(kind,))
            job_id = (await jobs.submit_task(kind, {}, "测试回执"))["id"]
            row = await jobs.queue.scoped(self.owner, self.key, job_id)
            self.assertEqual(row["backend"], backend)
            adapter.submit.assert_awaited_once()
            result = (await jobs.get_task_result(job_id))["result"]
            self.assertEqual(result, task_view(row)["result"])
            self.assertEqual(result["source"], backend)
            asset, = result["artifacts"]
            self.assertEqual((await self.files.read_file(asset["path"])).content, backend)

    async def test_restart_resumes_only_queued_and_keeps_history_when_unregistered(self) -> None:
        jobs = await self.jobs("windows")
        running = (await jobs.submit_task(KIND, {"wait": True}, "运行"))["id"]
        queued = (await jobs.submit_task(KIND, {}, "排队"))["id"]
        self.assertEqual((await jobs.queue.sync(queued))["state"], "queued")
        await self.harness.aclose()

        async with app.router.lifespan_context(app):
            jobs = await self.jobs("windows")
            self.assertEqual((await jobs.queue.sync(running))["state"], "interrupted")
            self.assertEqual((await self.terminal(queued))["state"], "completed")
            result = await jobs.get_task_result(queued)
            self.tid = str(uuid4())
            next_turn = await self.jobs("windows")
            unfinished = (await next_turn.submit_task(KIND, {"wait": True}, "运行"))["id"]
            self.assertNotEqual(unfinished, running)

        self.settings.native = Native(workspace_root=self.settings.native.workspace_root)
        async with app.router.lifespan_context(app):
            jobs = await self.jobs("sandbox")
            self.assertEqual((await jobs.queue.sync(unfinished))["state"], "interrupted")
            self.assertEqual(await jobs.get_task_result(queued), result)
            self.assertEqual(result["execution_environment"], "windows")
            self.assertTrue((await jobs.get_task_result(queued, log_after=0))["entries"])
            local = await self.jobs("windows")
            self.assertIn("error", await local.submit_task(KIND, {}, "取消登记后禁止提交"))

    async def test_worker_registration_does_not_add_model_tools(self) -> None:
        async def names(jobs: RunJobs | None) -> set[str]:
            async with prepare_tools(
                files=self.files, sandbox=None, owner=self.owner, executions=[], jobs=jobs,
            ) as groups:
                return {name for group in groups for name in group.tools}

        jobs = await self.jobs("sandbox")
        self.assertEqual(
            await names(jobs) - await names(None),
            {"list_tasks", "search_tasks", "get_task_result", "cancel_task"},
        )

    async def test_native_program_requires_windows_project_and_registered_kind(self) -> None:
        jobs = await self.jobs("windows")
        ordinary = RunJobs(
            jobs.queue, self.owner, self.key, self.tid, None, TEST_MODEL_ID, "测试", environment="windows",
        )
        self.assertIn("error", await ordinary.submit_task(KIND, {}, "缺少项目"))
        self.assertIn("error", await jobs.submit_task("unknown", {}, "未登记"))
        cloud = await self.jobs("sandbox")
        self.assertIn("error", await cloud.submit_task(KIND, {}, "云端不能使用本机程序"))
        self.assertIn("error", await cloud.submit("pwd", "无沙箱"))
        for scope in (jobs, ordinary, cloud):
            for kind in ("shell", "windows.shell"):
                self.assertIn("error", await scope.submit_task(kind, {"command": "pwd"}, "伪造命令"))
        self.assertFalse(await jobs.queue.rows(self.owner, self.key))

        other, _ = await app.state.auth.register("other", "test-password")
        project = await app.state.workspaces.create(other.id, "他人项目", execution_environment="windows")
        files = await app.state.workspaces.open(other.id, project.id)
        denied = RunJobs(
            jobs.queue, self.owner, self.key, self.tid, files, TEST_MODEL_ID, "测试", environment="windows",
        )
        with self.assertRaises(HTTPException) as error:
            await denied.submit_task(KIND, {}, "项目归属不匹配")
        self.assertEqual(error.exception.status_code, 410)
        owned = RunJobs(
            jobs.queue, other.id, str(uuid4()), str(uuid4()), files, TEST_MODEL_ID, "测试", environment="windows",
        )
        receipt = await owned.submit_task(KIND, {}, "另一账号在自己的项目中执行")
        self.assertEqual((await self.terminal(receipt["id"]))["state"], "completed")
        self.assertIn("error", await jobs.get_task_result(receipt["id"]))

    async def test_unavailable_sandbox_never_routes_a_command_to_native(self) -> None:
        attempts: list[httpx.Request] = []

        def unavailable(request: httpx.Request) -> httpx.Response:
            attempts.append(request)
            return httpx.Response(503)

        sandbox = await self.enterAsyncContext(
            httpx.AsyncClient(base_url="http://sandbox.test", transport=httpx.MockTransport(unavailable))
        )
        jobs = await self.jobs("sandbox")
        with patch.object(app.state.sessions, "sandbox", sandbox):
            job = (await jobs.submit("pwd", "查看目录"))["id"]
            row = await jobs.queue.sync(job)
        self.assertEqual((row["backend"], row["kind"], row["state"]), ("sandbox", "shell", "submitting"))
        self.assertEqual(task_view(row)["execution_environment"], "sandbox")
        self.assertGreaterEqual(len(attempts), 2)
        for request in attempts:
            self.assertEqual(request.url.path, f"/jobs/{self.owner}/{job}")
            self.assertEqual(json.loads(request.content)["command"], "pwd")
