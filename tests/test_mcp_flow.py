"""在隔离数据库和临时项目里验证 MCP 执行、统一结果和命令路由。"""

import asyncio
import json
import os
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import asyncpg
import httpx
from fastapi import HTTPException

from moegal_factory.app import app
from moegal_factory.chat.jobs import RunJobs
from moegal_factory.config import Model
from moegal_factory.environment import ExecutionEnvironment, set_environment
from moegal_factory.harness.tools import prepare_tools
from moegal_factory.jobs.executors import JobExecutor
from moegal_factory.jobs.queue import TERMINAL, task_view
from moegal_factory.jobs.results import TaskResult
from moegal_factory.mcp.config import MCPConfig, MCPServerConfig
from tests.services import TEST_MODEL_ID, test_services

KIND = "mcp.demo.echo"
WORK = "mcp.demo.work"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "mcp_server.py"


class MCPFlowTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.settings = await self.enterAsyncContext(test_services(model=Model()))
        self.settings.mcp = MCPConfig(servers={
            "demo": MCPServerConfig(
                transport="stdio",
                environment="windows",
                command=sys.executable,
                args=("-I", "-B", str(FIXTURE)),
                background_tools=("echo", "work"),
                workspace_tools={"work": {"inputs": "inputs", "output_directory": "output_directory"}},
                max_concurrency=1,
                timeout_seconds=30,
            ),
        })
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
        async with asyncio.timeout(35):
            while True:
                row = await app.state.sessions.jobs.sync(job_id)
                self.assertIsNotNone(row)
                if row["state"] in TERMINAL:
                    return row
                await asyncio.sleep(0.05)

    async def test_plain_mcp_tool_delivers_one_result_to_project_panel_and_agent(self) -> None:
        jobs = await self.jobs("windows")
        payload = {"text": "中文参数", "numbers": [1, 2]}
        with patch.dict(os.environ, MOEGAL_TEST_SECRET="仅限父进程"):
            job = (await jobs.submit_task(KIND, payload, "测试"))["id"]
            row = await self.terminal(job)
        self.assertEqual((row["backend"], row["kind"], row["command"]), ("mcp.demo", KIND, ""))
        self.assertEqual(row["execution_environment"], "windows")
        self.assertEqual(json.loads(row["payload"])["workspace_task"]["parameters"], payload)
        self.assertEqual(row["state"], "completed", row["snapshot"])
        receipt = await jobs.get_task_result(job)
        self.assertEqual(receipt["execution_environment"], "windows")
        result = receipt["result"]
        self.assertNotEqual(result["pid"], os.getpid())
        self.assertEqual(result["workspace"], jobs.project)
        self.assertEqual({key: result[key] for key in payload}, payload)
        self.assertEqual(result["args"], [])
        self.assertFalse(result["inherited_secret"])
        self.assertEqual(task_view(row)["result"], result)
        self.assertEqual(task_view(row)["execution_environment"], "windows")
        self.assertNotIn("payload", task_view(row))
        self.assertEqual((await jobs.search_tasks(state="completed"))["items"][0]["id"], job)

        self.assertNotIn("outputs", result)
        entries = (await jobs.get_task_result(job, log_after=0))["entries"]
        self.assertTrue(any("收到测试参数" in item["content"] for item in entries))
        tail = await jobs.get_task_result(job, log_after=entries[-1]["seq"])
        self.assertEqual(tail["entries"], [])

    async def test_cancel_releases_server_slot_for_a_different_tool(self) -> None:
        jobs = await self.jobs("windows")
        slow = (await jobs.submit_task(KIND, {"wait": True}, "等待"))["id"]
        next_job = (await jobs.submit_task(WORK, {"report": True}, "下一项", output_directory="文档"))["id"]
        self.assertEqual((await jobs.queue.sync(next_job))["state"], "queued")
        cancelled = await jobs.queue.cancel(self.owner, self.key, slow)
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertTrue(cancelled["ended_by_user"])
        row = await self.terminal(next_job)
        self.assertEqual(row["state"], "completed", row["snapshot"])
        output, = task_view(row)["result"]["outputs"]
        self.assertEqual(output["path"], "文档/answer.txt")
        self.assertEqual((await self.files.read_file(output["path"])).content, "测试产物")
        self.assertEqual((await self.files.file_info(output["path"])).version, output["version"])
        self.assertNotIn("content", output)
        self.assertNotIn("artifacts", [entry.name for entry in await self.files.list_directory()])

    async def test_live_progress_cancel_and_queued_session_restore(self) -> None:
        jobs = RunJobs(
            app.state.sessions.jobs, self.owner, self.key, self.tid, None, TEST_MODEL_ID, "测试",
            environment="windows",
        )
        slow = (await jobs.submit_task(KIND, {"wait": True, "progress": True}, "进度"))["id"]
        async with asyncio.timeout(20):
            while True:
                row = await jobs.queue.sync(slow)
                self.assertEqual(row["state"], "running", row["snapshot"])
                logs = await jobs.queue.logs(self.owner, self.key, slow)
                if task_view(row).get("progress") == 25 and any(
                    "第 19 条日志" in entry["content"] for entry in logs["entries"]
                ):
                    break
                await asyncio.sleep(0.03)
        self.assertEqual((await jobs.list_tasks())["执行中"][0]["progress"], 25)
        stage = {"name": "正在处理", "completed": 1, "total": 4}
        self.assertEqual((await jobs.get_task_result(slow))["stage"], stage)
        logs = await jobs.queue.logs(self.owner, self.key, slow)
        self.assertTrue(logs["truncated"])
        self.assertEqual(len(logs["entries"]), 16)

        local = app.state.workspaces.session_files(self.owner, self.key, "windows")
        await local.write_file("mesh.txt", "已提交", None)
        version = (await local.file_info("mesh.txt")).version
        original = {"path": "mesh.txt", "version": version}
        queued = (await jobs.submit_task(WORK, {}, "检查版本", inputs=[original]))["id"]
        good = (await jobs.submit_task(WORK, {}, "保留工作区", inputs=[{"path": "mesh.txt"}]))["id"]
        self.assertEqual((await jobs.queue.sync(queued))["state"], "queued")
        await local.write_file("mesh.txt", "排队期间更新", (await local.read_file("mesh.txt")).version)
        await set_environment(app.state.workspaces.pool, self.owner, "sandbox")
        self.assertEqual((await jobs.cancel_task(slow))["stage"], stage)
        await self.harness.aclose()

        async with app.router.lifespan_context(app):
            jobs = RunJobs(
                app.state.sessions.jobs, self.owner, self.key, self.tid, None, TEST_MODEL_ID, "新一轮",
                environment="sandbox",
            )
            self.assertEqual((await jobs.queue.logs(self.owner, self.key, slow))["entries"], logs["entries"])
            self.assertEqual((await self.terminal(queued))["state"], "failed")
            self.assertEqual((await jobs.get_task_result(queued))["result"]["error_type"], "input")
            self.assertEqual((await self.terminal(good))["state"], "completed")
            result = (await jobs.get_task_result(good))["result"]
            self.assertEqual(result["workspace"], self.key)
            self.assertEqual(result["inputs"][0]["version"], (await app.state.workspaces.session_files(
                self.owner, self.key, "windows",
            ).file_info("mesh.txt")).version)

    async def test_only_confirmed_regular_files_can_be_delivered(self) -> None:
        jobs = await self.jobs("windows")
        await self.files.write_file("out/ok.txt", "结果", None)
        await self.files.write_file("other.txt", "原有文件", None)
        await self.files.write_file("memory/test.md", "保留", None)
        for path in (
            "out/missing.bin", "out/../other.txt", "out/ok.TXT", "other.txt", "memory/test.md",
            "user_upload/原件.glb", "out", "C:/model.glb", "out/" + "x" * 70000,
        ):
            with self.subTest(path=path):
                reply = TaskResult.model_validate({
                    "result": {"score": 5},
                    "outputs": [{"path": "out/ok.txt"}, {"path": path}],
                })
                with patch("moegal_factory.mcp.client.call_background", return_value=reply):
                    job = (await jobs.submit_task(WORK, {}, "交付", output_directory="out"))["id"]
                    row = await self.terminal(job)
                    self.assertEqual(row["state"], "failed")
                    result = task_view(row)["result"]
                    self.assertEqual((result["error_type"], result["execution_completed"]), ("delivery", True))
                    self.assertEqual(result["score"], 5)
                    self.assertNotIn("outputs", result)
        self.assertEqual((await self.files.read_file("out/ok.txt")).content, "结果")

    async def test_mcp_server_cannot_assign_output_versions(self) -> None:
        jobs = await self.jobs("windows")
        await self.files.write_file("answer.txt", "原文件", None)
        job = (await jobs.submit_task(WORK, {"forged": True}, "检查回执"))["id"]
        row = await self.terminal(job)
        result = task_view(row)["result"]
        self.assertEqual((row["state"], result["error_type"]), ("failed", "execution"))
        self.assertNotIn("outputs", result)

    async def test_protected_paths_never_reach_mcp(self) -> None:
        jobs = await self.jobs("windows")
        self.assertIn("error", await jobs.submit_task(WORK, {}, "无效路径", inputs=[{"path": "a\x00b"}]))
        self.assertIn("error", await jobs.submit_task(KIND, {"weight": float("nan")}, "无效参数"))
        self.assertFalse(await jobs.queue.rows(self.owner, self.key))
        await self.files.write_file("memory/test.md", "保留", None)
        with patch("moegal_factory.mcp.client.call_background") as call:
            for path in ("memory/test.md", "USER_UPLOAD/test.png", "../other", "C:/model.glb", "x/../y"):
                for options in ({"inputs": [{"path": path}]}, {"output_directory": path}):
                    with self.subTest(options=options):
                        job = (await jobs.submit_task(WORK, {}, "校验输入", **options))["id"]
                        row = await self.terminal(job)
                        self.assertEqual(task_view(row)["result"]["error_type"], "input")
            call.assert_not_called()

    @skipUnless(sys.platform == "win32", "仅 Windows 验证 MCP stdio 服务的子进程回收")
    async def test_cancel_stops_stdio_descendants_and_deletes_private_scratch(self) -> None:
        """用已启动的子进程句柄确认取消真正结束了进程，临时目录已清理。"""
        import win32api
        import win32con
        import win32event

        jobs = await self.jobs("windows")
        job = (await jobs.submit_task(KIND, {"wait": True, "probe_child": True}, "进程清理"))["id"]
        async with asyncio.timeout(20):
            while True:
                row = await jobs.queue.sync(job)
                self.assertEqual(row["state"], "running", row["snapshot"])
                logs = await jobs.queue.logs(self.owner, self.key, job)
                fields = dict(
                    entry["content"].strip().split("=", 1) for entry in logs["entries"] if "=" in entry["content"]
                )
                if "pid" in fields and "scratch" in fields:
                    break
                await asyncio.sleep(0.05)
        scratch = Path(fields["scratch"])
        self.assertTrue((scratch / "intermediate.bin").is_file())
        handle = win32api.OpenProcess(win32con.SYNCHRONIZE, False, int(fields["pid"]))
        self.addCleanup(handle.Close)
        self.assertEqual(win32event.WaitForSingleObject(handle, 0), win32event.WAIT_TIMEOUT)
        self.assertEqual((await jobs.cancel_task(job))["state"], "cancelled")
        code = await asyncio.to_thread(win32event.WaitForSingleObject, handle, 3000)
        self.assertEqual(code, win32event.WAIT_OBJECT_0)
        self.assertFalse(scratch.exists())

    async def test_agent_can_cancel_queued_and_running_mcp_tasks(self) -> None:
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

    async def test_queue_checks_workspace_references_for_all_executors(self) -> None:
        jobs = await self.jobs("sandbox")
        adapter = AsyncMock(spec=JobExecutor)
        jobs.queue.executors.register("remote", adapter, kinds=("test.remote",))
        await self.files.write_file("report.md", "测试", None)
        info = await self.files.file_info("report.md")
        adapter.submit.return_value = {
            "state": "completed", "result": {"needs_review": True, "warnings": ["检查"]},
            "outputs": [{"path": "report.md", "role": "report"}],
        }
        job = (await jobs.submit_task("test.remote", {}, "检查文件"))["id"]
        receipt = await jobs.get_task_result(job)
        result = receipt["result"]
        self.assertTrue(result["needs_review"])
        self.assertEqual(result["warnings"], ["检查"])
        self.assertEqual(result["outputs"], [{
            "path": info.path, "role": "report", "version": info.version,
            "size": info.size, "media_type": info.media_type,
        }])
        adapter.submit.return_value = {"state": "completed", "result": result}
        forged = (await jobs.submit_task("test.remote", {}, "跳过校验"))["id"]
        receipt = await jobs.get_task_result(forged)
        self.assertEqual(receipt["state"], "failed")
        self.assertNotIn("outputs", receipt["result"])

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

        self.settings.mcp = MCPConfig()
        async with app.router.lifespan_context(app):
            jobs = await self.jobs("sandbox")
            self.assertEqual((await jobs.queue.sync(unfinished))["state"], "interrupted")
            self.assertEqual(await jobs.get_task_result(queued), result)
            self.assertEqual(result["execution_environment"], "windows")
            self.assertTrue((await jobs.get_task_result(queued, log_after=0))["entries"])
            local = await self.jobs("windows")
            self.assertIn("error", await local.submit_task(KIND, {}, "取消登记后禁止提交"))

    async def test_legacy_native_records_never_restart_as_a_matching_mcp_tool(self) -> None:
        """即使旧任务类型与新 MCP 工具同名，排队项也只能中断，历史结果仍可查。"""
        jobs = await self.jobs("windows")
        identifiers = {state: str(uuid4()) for state in ("submitting", "queued", "running", "completed")}
        completed = {"message": "旧任务已结束"}
        for state, job_id in identifiers.items():
            snapshot = {"state": state, "created": 1}
            if state == "completed":
                snapshot.update(finished=2, result=completed)
            await jobs.queue.pool.execute(
                """INSERT INTO moegal_jobs
                   (id,owner,session_id,turn_id,project,model,prompt,command,description,
                    backend,kind,execution_environment,state,snapshot)
                   VALUES($1,$2,$3,$4,$5,$6,'测试','','升级前任务','native',$7,'windows',$8,$9)""",
                job_id, self.owner, self.key, self.tid, jobs.project, TEST_MODEL_ID, KIND,
                state, json.dumps(snapshot),
            )
        await self.harness.aclose()
        async with app.router.lifespan_context(app):
            jobs = await self.jobs("windows")
            self.assertTrue(jobs.can_submit(KIND))
            with patch("moegal_factory.mcp.client.call_background") as call:
                await jobs.queue.poll()
                for state in ("submitting", "queued", "running"):
                    task = await jobs.get_task_result(identifiers[state])
                    self.assertEqual(task["state"], "interrupted")
                call.assert_not_called()
            history = identifiers["completed"]
            self.assertEqual((await jobs.get_task_result(history))["result"], completed)
            entries = (await jobs.get_task_result(history, log_after=0))["entries"]
            self.assertIn(completed["message"], entries[-1]["content"])

    async def test_job_management_does_not_expose_generic_dispatch(self) -> None:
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

    async def test_stdio_requires_windows_environment_and_registered_background_tool(self) -> None:
        jobs = await self.jobs("windows")
        ordinary = RunJobs(
            jobs.queue, self.owner, self.key, self.tid, None, TEST_MODEL_ID, "测试", environment="windows",
        )
        self.assertTrue(ordinary.can_submit(KIND))
        self.assertIn("error", await jobs.submit_task("unknown", {}, "未登记"))
        self.assertIn("error", await jobs.submit_task("mcp.demo.peek", {}, "前台工具不能作为后台任务提交"))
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
