"""用隔离数据库和内存执行器验证后台任务调度，不启用真实沙箱或宿主机命令。"""

import asyncio
import json
import unittest
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx
from fastapi import HTTPException
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from moegal_factory.app import app
from moegal_factory.chat.jobs import RunJobs
from moegal_factory.chat.service import Sessions
from moegal_factory.database import initialize
from moegal_factory.jobs.executors import ExecutorUnavailable, JobRejected, JobRequest
from moegal_factory.jobs.queue import task_view
from moegal_factory.jobs.registry import ExecutorRegistry
from tests.services import TEST_MODEL_ID, test_services


class InspectionExecutor:
    """只在内存中记录任务和回执，可模拟首次提交响应丢失。"""

    def __init__(self) -> None:
        self.submissions: list[JobRequest] = []
        self.checks: list[JobRequest] = []
        self.cancellations: list[tuple[str, bool]] = []
        self.reads: list[tuple[str, int, bool]] = []
        self.lose_receipt = False
        self.done = False

    async def submit(self, job: JobRequest) -> dict:
        self.submissions.append(job)
        if self.lose_receipt:
            self.lose_receipt = False
            raise ExecutorUnavailable()
        return {"state": "running", "started": 2, "admitted": 1, "queued": False}

    async def status(self, job: JobRequest) -> dict:
        self.checks.append(job)
        return {
            "state": "completed" if self.done else "running",
            "started": 2,
            "admitted": 1,
            "queued": False,
            "result": {"triangles": 12345} if self.done else None,
        }

    async def cancel(self, job: JobRequest, *, discard: bool, submitting: bool) -> dict:
        self.cancellations.append((job.id, discard))
        return {"state": "cancelled"}

    async def logs(
        self,
        job: JobRequest,
        *,
        after: int,
        recent: bool,
        terminal: bool,
    ) -> dict:
        self.reads.append((job.id, after, recent))
        entry = {"seq": 1, "at": 2, "stream": "stdout", "content": "读取网格"}
        return {"entries": [entry] if after == 0 else [], "truncated": False}


class JobExecutors(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await self.enterAsyncContext(test_services())
        self.executor = InspectionExecutor()
        self.owner, self.key, self.tid = (str(uuid4()) for _ in range(3))
        self.tools: list[set[str]] = []
        self.wakes: list[str] = []

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            self.tools.append({tool.name for tool in info.function_tools})
            return ModelResponse(parts=[TextPart("等待检查")])

        async def stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
            self.tools.append({tool.name for tool in info.function_tools})
            self.wakes.append(repr(messages[-1].parts))
            yield "已完成检查"

        # 手动轮询，精确控制任务完成、重启和自动续答的先后顺序。
        self.enterContext(patch("moegal_factory.app.monitor_jobs", return_value=None))
        self.enterContext(patch("moegal_factory.app.create_provider"))
        agent = Agent(FunctionModel(respond, stream_function=stream))
        self.enterContext(patch("moegal_factory.app.create_agent", return_value=agent))
        title = Agent(FunctionModel(lambda *_: ModelResponse(parts=[TextPart("检查模型")])))
        self.enterContext(patch("moegal_factory.app.create_title_agent", return_value=title))
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app))
        )

    @asynccontextmanager
    async def server(self, backend: str | None = "mock") -> AsyncIterator[Sessions]:
        async with app.router.lifespan_context(app):
            sessions = app.state.sessions
            self.assertIsNone(sessions.sandbox)
            if backend is not None:
                sessions.jobs.executors.register(backend, self.executor, kinds=("test.inspect",))
            yield sessions

    def run_jobs(self, sessions: Sessions) -> RunJobs:
        return RunJobs(sessions.jobs, self.owner, self.key, self.tid, None, TEST_MODEL_ID, "检查模型")

    async def register_user(self) -> None:
        response = await self.client.post(
            "/auth/register", json={"username": "tester", "password": "test-password"}
        )
        response.raise_for_status()
        self.owner = response.json()["id"]

    async def test_without_sandbox_progress_and_wake_reach_the_original_chat(self) -> None:
        async with self.server() as sessions:
            await self.register_user()
            response = await self.client.post("/chat", json={"message": "检查模型"})
            response.raise_for_status()
            self.key = response.json()["session_id"]
            path = "/sessions/" + self.key
            self.tid = (await self.client.get(path)).json()["turns"][0]["id"]
            jobs = self.run_jobs(sessions)
            receipt = await jobs.submit_task("test.inspect", {"source": "a.glb"}, "检查模型")
            task, = (await jobs.list_tasks())["执行中"]
            self.assertEqual(task["id"], receipt["id"])
            self.assertEqual(task["recent_output"][0]["content"], "读取网格")
            self.executor.done = True
            await sessions.poll_jobs(app.state.agent, app.state.catalog)
            await asyncio.gather(*sessions._workers)
            await sessions.poll_jobs(app.state.agent, app.state.catalog)
            first, wake = (await self.client.get(path)).json()["turns"]
            task, = first["tasks"]
            self.assertEqual(task["kind"], "test.inspect")
            self.assertNotIn("payload", task)
            self.assertEqual(task["result"], {"triangles": 12345})
            self.assertTrue(wake["task_update"])
            self.assertEqual(wake["assistant"], "已完成检查")
            self.assertEqual(len(self.wakes), 1)
            self.assertIn("12345", self.wakes[0])
            self.assertEqual(len(self.tools), 2)
            for names in self.tools:
                self.assertTrue({"list_tasks", "search_tasks", "get_task_result", "cancel_task"} <= names)
                self.assertFalse({"submit_command", "run_command"} & names)

        # 所有执行器下线后，仍可回查本会话的快照，实时日志需要原执行器。
        async with self.server(None) as sessions:
            jobs = self.run_jobs(sessions)
            self.assertTrue(await sessions.jobs.available(self.owner, self.key))
            self.assertFalse(await sessions.jobs.available(self.owner, str(uuid4())))
            saved = await jobs.get_task_result(receipt["id"])
            self.assertEqual(saved["result"], {"triangles": 12345})
            self.assertIn("error", await jobs.get_task_result(receipt["id"], log_after=0))

    async def test_restart_retains_payload_id_and_original_backend(self) -> None:
        self.executor.lose_receipt = True
        payload = {"source": "a.glb", "options": {"mesh": 0, "uv": True}}
        async with self.server() as sessions:
            receipt = await self.run_jobs(sessions).submit_task("test.inspect", payload, "检查模型")
            self.assertEqual([job.id for job in self.executor.submissions], [receipt["id"]] * 2)
            self.assertEqual(self.executor.submissions[-1].payload, payload)

        # 同一类型改绑其他执行器，不能转派已有任务，也不能回退到沙箱。
        async with self.server("replacement") as sessions:
            sessions.sandbox = self.client
            with patch.object(self.client, "request") as sandbox_request:
                await sessions.poll_jobs(None, None)
                sandbox_request.assert_not_called()
            self.assertFalse(self.executor.checks)

        async with self.server() as sessions:
            jobs = self.run_jobs(sessions)
            await jobs.restore([])
            reordered = {"options": {"uv": True, "mesh": 0}, "source": "a.glb"}
            restored = await jobs.submit_task("test.inspect", reordered, "恢复检查")
            self.assertEqual(restored["id"], receipt["id"])
            self.assertEqual(len(self.executor.submissions), 2)
            await sessions.poll_jobs(None, None)
            self.assertEqual(self.executor.checks[-1].payload, payload)
            changed = await jobs.submit_task("test.inspect", {"source": "b.glb"}, "检查模型")
            self.assertNotEqual(changed["id"], receipt["id"])

    async def test_upgrade_backfills_legacy_location_once(self) -> None:
        async with self.server(None) as sessions:
            pool = sessions.jobs.pool
            # 只在本用例的隔离 schema 内模拟上一版任务表。
            await pool.execute("""
                ALTER TABLE moegal_jobs DROP COLUMN execution_environment;
                INSERT INTO moegal_jobs(id,owner,session_id,turn_id,model,prompt,command,description,backend,kind)
                VALUES ('1','u','s','t','m','','','','native','old.worker'),
                       ('2','u','s','t','m','','','','native','windows.shell'),
                       ('3','u','s','t','m','','','','sandbox','shell'),
                       ('4','u','s','t','m','','','','other','other.task')
            """)
            await initialize(pool)
            await pool.execute("""
                INSERT INTO moegal_jobs(id,owner,session_id,turn_id,model,prompt,command,description,
                                        backend,kind,execution_environment)
                VALUES ('5','u','s','t','m','','','','mcp.sample','mcp.sample.inspect','windows')
            """)
            await initialize(pool)
            rows = await pool.fetch("SELECT * FROM moegal_jobs ORDER BY id")
            self.assertEqual(
                [task_view(row)["execution_environment"] for row in rows],
                ["windows", "windows", "sandbox", "sandbox", "windows"],
            )

    async def test_mcp_environment_is_fixed_at_submission_and_bound_to_workspace(self) -> None:
        async with self.server(None) as sessions:
            queue = sessions.jobs
            with self.assertRaises(ValueError):
                queue.executors.register("mcp.ambiguous", self.executor, kinds=("mcp.ambiguous.inspect",))
            queue.executors.register(
                "mcp.desktop", self.executor, kinds=("mcp.desktop.inspect",), environment="windows",
            )
            queue.executors.register(
                "mcp.cloud", self.executor, kinds=("mcp.cloud.inspect",), environment="sandbox",
            )
            windows = RunJobs(
                queue, self.owner, self.key, self.tid, None, TEST_MODEL_ID, "检查模型", environment="windows",
            )
            sandbox = self.run_jobs(sessions)
            self.assertIn("error", await windows.submit_task("mcp.cloud.inspect", {}, "错误位置"))
            self.assertIn("error", await sandbox.submit_task("mcp.desktop.inspect", {}, "错误位置"))
            self.assertFalse(self.executor.submissions)
            for jobs, backend in ((windows, "mcp.desktop"), (sandbox, "mcp.cloud")):
                kind = f"{backend}.inspect"
                job = (await jobs.submit_task(kind, {}, "检查模型"))["id"]
                row = await queue.scoped(self.owner, self.key, job)
                self.assertEqual((row["backend"], row["kind"]), (backend, kind))
                self.assertEqual(task_view(row)["execution_environment"], jobs.environment)
            directories = await queue.pool.fetch(
                "SELECT execution_environment FROM moegal_session_upload_dirs WHERE owner=$1 AND session_id=$2",
                self.owner, self.key,
            )
            self.assertCountEqual([row["execution_environment"] for row in directories], ["windows", "sandbox"])

    async def test_missing_mcp_routes_interrupt_once_and_preserve_log_tail(self) -> None:
        async with self.server(None) as sessions:
            queue = sessions.jobs
            kind = "mcp.demo.inspect"
            jobs = self.run_jobs(sessions)
            wrong_route = Mock()
            entry = {"seq": 3, "at": 2, "stream": "stdout", "content": "已读取网格"}
            for state, replacement in (
                ("submitting", None), ("queued", "another_tool"), ("running", "windows"),
            ):
                with self.subTest(state=state):
                    queue.executors = ExecutorRegistry()
                    queue.executors.register("mcp.demo", self.executor, kinds=(kind,), environment="sandbox")
                    job = (await jobs.submit_task(kind, {}, "检查模型"))["id"]
                    await queue.pool.execute(
                        "UPDATE moegal_jobs SET state=$2, snapshot=$3 WHERE id=$1",
                        job, state, json.dumps({"log_tail": [entry], "progress": 40}),
                    )
                    queue.executors = ExecutorRegistry()
                    if replacement == "another_tool":
                        queue.executors.register(
                            "mcp.demo", self.executor, kinds=("mcp.demo.other",),
                            environment="sandbox", committed=wrong_route,
                        )
                    elif replacement == "windows":
                        queue.executors.register(
                            "mcp.demo", self.executor, kinds=(kind,), environment="windows", committed=wrong_route,
                        )
                    await queue.poll()
                    first = await queue.scoped(self.owner, self.key, job)
                    self.assertEqual((first["state"], first["execution_environment"]), ("interrupted", "sandbox"))
                    self.assertEqual(task_view(first)["progress"], 40)
                    self.assertIsNotNone(first["notice"])
                    await queue.poll()
                    self.assertEqual(await queue.scoped(self.owner, self.key, job), first)
                    logs = await queue.logs(self.owner, self.key, job, 0)
                    self.assertEqual(logs, {"entries": [entry], "truncated": True})
                    self.assertFalse((await queue.logs(self.owner, self.key, job, 3))["entries"])
            self.assertEqual(len(self.executor.submissions), 3)
            self.assertFalse(self.executor.checks)
            self.assertFalse(self.executor.reads)
            self.assertFalse(self.executor.cancellations)
            wrong_route.assert_not_called()

    async def test_pending_agent_cancellation_survives_restart_and_notifies_once(self) -> None:
        async with self.server() as sessions:
            await self.register_user()
            reply = await self.client.post("/chat", json={"message": "检查模型"})
            self.key = reply.raise_for_status().json()["session_id"]
            path = "/sessions/" + self.key
            self.tid = (await self.client.get(path)).json()["turns"][0]["id"]
            job_id = (await self.run_jobs(sessions).submit_task("test.inspect", {}, "检查模型"))["id"]

        async with self.server(None) as sessions:
            jobs = self.run_jobs(sessions)
            pending = await jobs.cancel_task(job_id)
            self.assertTrue(pending["cancel_requested"])
            self.assertEqual(pending["state"], "running")
            self.assertIsNone(pending["ended_by"])
            self.assertNotIn(job_id, jobs.seen)
            self.assertEqual(await jobs.get_task_result(job_id), pending)
            task, = (await jobs.list_tasks())["执行中"]
            self.assertTrue(task["cancel_requested"])
            # 用户重复点击结束，不能覆盖先前发起取消的 Agent。
            await sessions.jobs.cancel(self.owner, self.key, job_id)
            self.assertFalse(self.executor.cancellations)

        async with self.server() as sessions:
            with patch.object(self.executor, "cancel", return_value={"state": "running"}):
                await sessions.jobs.poll()
            await sessions.poll_jobs(app.state.agent, app.state.catalog)
            await asyncio.gather(*sessions._workers)
            await sessions.poll_jobs(app.state.agent, app.state.catalog)
            self.assertEqual(self.executor.cancellations, [(job_id, False)])
            self.assertEqual(len(self.wakes), 1)
            self.assertIn("Agent 已取消此任务", self.wakes[0])
            original, wake = (await self.client.get(path)).json()["turns"]
            self.assertTrue(wake["task_update"])
            task, = original["tasks"]
            self.assertEqual((task["state"], task["ended_by"]), ("cancelled", "agent"))
            self.assertFalse(task["ended_by_user"])

    async def test_cancel_returns_actual_result_when_task_finishes_first(self) -> None:
        async with self.server() as sessions:
            jobs = self.run_jobs(sessions)
            job_id = (await jobs.submit_task("test.inspect", {}, "检查模型"))["id"]
            finished = {"state": "completed", "result": {"triangles": 12345}}
            with patch.object(self.executor, "cancel", return_value=finished) as cancel:
                receipt = await jobs.cancel_task(job_id)
                self.assertEqual(receipt["state"], "completed")
                self.assertEqual(receipt["result"], finished["result"])
                self.assertIsNone(receipt["ended_by"])
                self.assertFalse(receipt["cancel_requested"])
                self.assertEqual(await jobs.cancel_task(job_id), receipt)
                cancel.assert_awaited_once()

    async def test_invalid_executor_responses_do_not_block_other_jobs(self) -> None:
        async with self.server() as sessions:
            other = InspectionExecutor()
            sessions.jobs.executors.register("other", other, kinds=("test.other",))
            jobs = self.run_jobs(sessions)
            first = await jobs.submit_task("test.inspect", {}, "读取网格")
            second = await jobs.submit_task("test.other", {}, "读取贴图")
            self.executor.done = True
            # 一个执行器失联或给出损坏的回执，另一个仍应能保存结果。
            responses = [
                TimeoutError(),
                {"state": "running", "started": "错误时间"},
                {"state": "completed", "id": first["id"]},
                {"state": "completed", "result": {"data": object()}},
                {"state": "submitting"},
            ]
            with patch.object(other, "status", side_effect=responses), self.assertLogs(
                "moegal_factory.jobs.queue", level="WARNING"
            ):
                for _ in responses:
                    await sessions.poll_jobs(None, None)
                    saved = await sessions.jobs.scoped(self.owner, self.key, second["id"])
                    self.assertEqual(saved["state"], "running")
                    self.assertEqual(json.loads(saved["snapshot"])["started"], 2)
            self.assertEqual((await jobs.get_task_result(first["id"]))["state"], "completed")
            self.assertEqual(len(other.submissions), 1)
            with patch.object(other, "logs", side_effect=TimeoutError()), self.assertLogs(
                "moegal_factory.jobs.queue", level="WARNING"
            ):
                task, = (await jobs.list_tasks())["执行中"]
                self.assertEqual(task["recent_output"], [])

    async def test_structured_submission_rejection_is_terminal(self) -> None:
        async with self.server() as sessions:
            jobs = self.run_jobs(sessions)
            failure = JobRejected({"phase": "submit", "message": "缺少输入文件"})
            with patch.object(self.executor, "submit", side_effect=failure) as submit:
                receipt = await jobs.submit_task("test.inspect", {}, "缺少模型")
                self.assertEqual(receipt["error"], "缺少输入文件")
                await sessions.poll_jobs(None, None)
                submit.assert_awaited_once()
            self.assertEqual((await jobs.get_task_result(receipt["id"]))["state"], "failed")

    async def test_only_sandbox_accepts_shell_including_legacy_rows(self) -> None:
        async with self.server() as sessions:
            queue = sessions.jobs
            for backend, kind in (("sandbox", "test.other"), ("other", "shell")):
                with self.assertRaises(ValueError):
                    queue.executors.register(backend, self.executor, kinds=(kind,))
            jobs = self.run_jobs(sessions)
            self.assertIn("error", await jobs.submit("echo test", "测试"))
            self.assertIn("error", await jobs.submit_task("missing", {}, "未登记的任务"))
            self.assertFalse(await queue.rows(self.owner, self.key))
            self.assertFalse(self.executor.submissions)
            job_id = str(uuid4())
            await queue.pool.execute(
                """INSERT INTO moegal_jobs(id,owner,session_id,turn_id,model,prompt,command,description)
                   VALUES($1,$2,$3,$4,$5,'测试','echo test','旧命令')""",
                job_id, self.owner, self.key, self.tid, TEST_MODEL_ID,
            )
            await queue.poll()
            self.assertFalse(self.executor.submissions)

            def sandbox(request: httpx.Request) -> httpx.Response:
                self.assertEqual(request.method, "PUT")
                self.assertEqual(request.url.path, f"/jobs/{self.owner}/{job_id}")
                self.assertEqual(json.loads(request.content)["command"], "echo test")
                return httpx.Response(200, json={"state": "completed", "queued": False})

            async with httpx.AsyncClient(
                base_url="http://sandbox", transport=httpx.MockTransport(sandbox)
            ) as client:
                sessions.sandbox = client
                self.assertIn("error", await jobs.submit_task("shell", {"command": "echo test"}, "测试"))
                await queue.poll()
            self.assertEqual((await queue.scoped(self.owner, self.key, job_id))["state"], "completed")
            self.assertFalse(self.executor.submissions)

    async def test_logs_cancellation_and_project_deletion_stay_scoped(self) -> None:
        async with self.server() as sessions:
            await self.register_user()
            project = await sessions.workspaces.create(self.owner, "角色")
            files = await sessions.workspaces.open(self.owner, project.id)
            queue = sessions.jobs
            jobs = RunJobs(queue, self.owner, self.key, self.tid, files, TEST_MODEL_ID, "检查模型")
            job_id = (await jobs.submit_task("test.inspect", {"source": "a.glb"}, "检查模型"))["id"]
            self.assertEqual(self.executor.submissions[0].project, str(project.id))
            for owner, key in ((str(uuid4()), self.key), (self.owner, str(uuid4()))):
                other = RunJobs(queue, owner, key, self.tid, None, TEST_MODEL_ID, "取消任务")
                self.assertEqual(await other.cancel_task(job_id), {"error": "任务不存在。"})
                for action in (queue.logs, queue.cancel):
                    with self.assertRaises(HTTPException) as caught:
                        await action(owner, key, job_id)
                    self.assertEqual(caught.exception.status_code, 404)
            self.assertFalse(self.executor.reads)
            self.assertFalse(self.executor.cancellations)
            await jobs.get_task_result(job_id, log_after=4)
            self.assertEqual(self.executor.reads, [(job_id, 4, False)])
            task = await queue.cancel(self.owner, self.key, job_id)
            self.assertEqual((task["state"], task["ended_by_user"]), ("cancelled", True))
            self.assertEqual((await jobs.cancel_task(job_id))["ended_by"], "user")
            second = await jobs.submit_task("test.inspect", {"source": "b.glb"}, "检查模型")
            await sessions.delete_workspace(project.id, self.owner)
            self.assertIn((job_id, False), self.executor.cancellations)
            self.assertIn((second["id"], True), self.executor.cancellations)
            self.assertFalse(await queue.pool.fetch("SELECT id FROM moegal_jobs"))
