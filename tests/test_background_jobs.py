import asyncio
import json
import os
import sqlite3
import unittest
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from xml.etree.ElementTree import fromstring
from unittest.mock import patch
from uuid import uuid4

import asyncpg
import httpx
from fastapi import HTTPException
from pydantic_ai import Agent, Conversation
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

from moegal_factory.app import app, filesystem_client
from tests.services import live_cloud_settings
from moegal_factory.chat.history import session_detail, session_summary
from moegal_factory.chat.jobs import RunJobs, TaskEvent
from moegal_factory.jobs.executors import JobRequest
from moegal_factory.jobs.queue import ACTIVE, JobQueue
from moegal_factory.jobs.registry import ExecutorRegistry
from moegal_factory.chat.store import ChatStore
from moegal_factory.database import initialize
from moegal_factory.harness.run import ChatRun
from moegal_factory.harness.tools import prepare_tools
from moegal_factory.models.capabilities import EffortOptions
from moegal_factory.models.catalog import ModelOption
from sandbox_service.app import app as node_app
from sandbox_service.config import Settings as NodeSettings
from sandbox_service.jobs import BackgroundJobs
from tests.services import test_services


class Runtime:
    def __init__(self):
        self.config = SimpleNamespace(background_slots=1, background_seconds=3600)
        self.containers_by_job = {}
        self.service = self
        self.release = asyncio.Event()

    def workspace(self, owner, project, session):
        return None

    async def create(self, job, _directory, _seconds, uploads=None):
        self.containers_by_job[job] = [job]
        return job

    def containers(self, job):
        return self.containers_by_job.get(job, [])

    def inspect(self, job, *_, uploads=None):
        return job

    async def execute(self, container, command, seconds, on_log):
        on_log("stdout", "进行到第二步\n")
        await self.release.wait()
        return dict(status="completed", exit_code=0, stdout="完成", stderr="", truncated=False)

    async def kill_sandbox(self, job):
        self.containers_by_job.pop(job, None)


class NodeJobs(unittest.IsolatedAsyncioTestCase):
    async def harness_node(self) -> tuple[BackgroundJobs, RunJobs]:
        """将调度器连到真实的沙箱路由和队列，仅替换容器运行时。"""
        settings = await self.enterAsyncContext(test_services())
        pool = await self.enterAsyncContext(
            asyncpg.create_pool(settings.database.dsn.get_secret_value(), min_size=1)
        )
        await initialize(pool)
        db = sqlite3.connect(":memory:", isolation_level=None)
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        runtime = Runtime()
        node = BackgroundJobs(SimpleNamespace(db=db, runtime=runtime))
        self.addAsyncCleanup(node.shutdown)
        self.enterContext(patch.object(node_app.state, "manager", SimpleNamespace(jobs=node), create=True))
        self.enterContext(patch.object(node_app.state, "token", "node-test", create=True))
        client = await self.enterAsyncContext(httpx.AsyncClient(
            base_url="http://node", transport=httpx.ASGITransport(node_app),
            headers={"Authorization": "Bearer node-test"},
        ))
        queue = JobQueue(pool, ExecutorRegistry(lambda: client), lambda _: None)
        owner, session, turn = (str(uuid4()) for _ in range(3))
        return node, RunJobs(queue, owner, session, turn, None, "test", "检查执行结果")

    async def test_harness_uses_the_node_even_when_container_start_fails(self) -> None:
        node, jobs = await self.harness_node()
        runtime, queue = node.runtime, jobs.queue
        # 创建失败时节点会暂时保留该名额，第二个名额用于验证后续任务。
        runtime.config.background_slots = 2
        runtime.release.set()
        with patch.object(runtime, "create", side_effect=RuntimeError("container unavailable")) as create:
            with self.assertLogs("sandbox_service.jobs", level="ERROR"):
                receipt = await jobs.submit("pwd", "检查工作目录")
                await asyncio.gather(*list(node.workers.values()))
            await queue.poll()
            create.assert_awaited_once()
        failed = await jobs.get_task_result(receipt["id"])
        self.assertEqual(failed["state"], "failed")
        self.assertIn("沙箱启动或执行失败", failed["result"]["stderr"])
        self.assertEqual(node.row(jobs.owner, receipt["id"])["command"], "pwd")
        # 容器恢复后只执行新任务，原任务保持失败。
        next_job = await jobs.submit("pwd", "重新检查工作目录")
        await asyncio.gather(*list(node.workers.values()))
        await queue.poll()
        self.assertEqual((await jobs.get_task_result(next_job["id"]))["state"], "completed")
        self.assertEqual((await jobs.get_task_result(receipt["id"]))["state"], "failed")
        self.assertEqual(node.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 2)

    async def test_agent_cancels_one_running_job_and_consumes_its_result_once(self) -> None:
        node, origin = await self.harness_node()
        store = ChatStore(origin.queue.pool)
        await store.install_guard()
        running = (await origin.submit("render old", "旧预览"))["id"]
        queued = (await origin.submit("render new", "新预览"))["id"]
        self.assertEqual(node.status(origin.owner, queued)["state"], "queued")
        # 切换环境后，原任务仍由原节点取消，无需本轮有提交命令的能力。
        jobs = RunJobs(
            origin.queue, origin.owner, origin.key, str(uuid4()), None, "test", "停掉旧预览",
            environment="windows",
        )

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            self.assertNotIn("submit_command", {tool.name for tool in info.function_tools})
            part = next((p for p in messages[-1].parts if isinstance(p, ToolReturnPart)), None)
            if part is None:
                return ModelResponse(parts=[ToolCallPart("list_tasks", {})])
            if part.tool_name == "list_tasks":
                target, = part.content["执行中"]
                self.assertEqual(target["id"], running)
                return ModelResponse(parts=[ToolCallPart("cancel_task", {"job_id": target["id"]})])
            self.assertEqual(part.tool_name, "cancel_task")
            result = part.content
            self.assertEqual((result["state"], result["ended_by"]), ("cancelled", "agent"))
            self.assertFalse(result["ended_by_user"])
            self.assertFalse(result["cancel_requested"])
            self.assertEqual(result["execution_environment"], "sandbox")
            self.assertIn("进行到第二步", result["result"]["stdout"])
            return ModelResponse(parts=[TextPart("旧预览已取消")])

        tools = prepare_tools(files=None, sandbox=None, owner=jobs.owner, executions=[], jobs=jobs, environment="windows")
        run = ChatRun(
            Agent(FunctionModel(respond)), jobs.owner, jobs.key, None, ModelOption(id="test", name="Test"),
            None, tools, jobs, environment="windows",
        )
        result = await run.reply(jobs.prompt, Conversation(conversation_id=jobs.key))
        self.assertEqual(result.output, "旧预览已取消")
        self.assertEqual(node.status(jobs.owner, running)["state"], "cancelled")
        self.assertEqual(node.status(jobs.owner, queued)["state"], "running")
        messages = result.new_messages()
        self.assertFalse([p for m in messages for p in m.parts if isinstance(p, TaskEvent) and p.job_id == running])
        await jobs.restore(messages)
        self.assertEqual(jobs.seen[running], 2)
        await store.save(result, scope=jobs.owner)
        self.assertEqual((await jobs.queue.scoped(jobs.owner, jobs.key, running))["delivered"], 2)

    async def test_node_api_capacity_is_shared_and_timeout_releases_a_slot(self):
        class TimedRuntime(Runtime):
            async def execute(self, container, command, seconds, on_log):
                if command == "slow":
                    on_log("stderr", "正在处理")
                    await self.release.wait()
                    raise TimeoutError
                return await super().execute(container, command, seconds, on_log)
        db = sqlite3.connect(":memory:", isolation_level=None)
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        runtime = TimedRuntime()
        runtime.config.background_slots = NodeSettings.background_slots
        jobs = BackgroundJobs(SimpleNamespace(db=db, runtime=runtime))
        self.addAsyncCleanup(jobs.shutdown)
        self.enterContext(patch.object(node_app.state, "manager", SimpleNamespace(jobs=jobs), create=True))
        self.enterContext(patch.object(node_app.state, "token", "node-test", create=True))
        client = await self.enterAsyncContext(httpx.AsyncClient(base_url="http://node", transport=httpx.ASGITransport(node_app)))
        first_owner, second_owner = str(uuid4()), str(uuid4())
        session = str(uuid4())
        command = {"description": "耗时任务", "command": "slow", "session": session}
        paths = [f"/jobs/{first_owner}/{uuid4()}" for _ in range(10)] + [f"/jobs/{second_owner}/{uuid4()}"]
        self.assertEqual((await client.put(paths[0], json=command)).status_code, 401)
        client.headers["Authorization"] = "Bearer node-test"
        for index, path in enumerate(paths):
            receipt = await client.put(path, json=command)
            receipt.raise_for_status()
            self.assertEqual(receipt.json()["queued"], index >= 10)
        await asyncio.sleep(0)
        logs = (await client.get(paths[0] + "/logs")).json()
        self.assertEqual(logs["entries"][0]["stream"], "stderr")
        self.assertEqual((await client.get(paths[0].replace(first_owner, second_owner))).status_code, 404)
        runtime.release.set()
        while jobs.workers:
            await asyncio.gather(*list(jobs.workers.values()))
            await asyncio.sleep(0)
        for path in paths:
            status = (await client.get(path)).json()
            self.assertEqual((status["state"], status["result"]["stderr"]), ("timed_out", "正在处理"))
        self.assertIsNotNone((await client.get(paths[-1])).json()["admitted"])

    async def test_fifo_idempotent_receipts_log_cursor_cancel_and_recovery(self):
        db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        runtime = Runtime()
        jobs = BackgroundJobs(SimpleNamespace(db=db, runtime=runtime))
        self.addAsyncCleanup(jobs.shutdown)
        def submit(key):
            return jobs.submit("owner", "session", key, None, "echo " + key, key)
        self.assertFalse(submit("a")["queued"])
        self.assertTrue(submit("b")["queued"])
        self.assertTrue(submit("c")["queued"])
        self.assertTrue(submit("d")["queued"])
        await asyncio.sleep(0)
        self.assertEqual(submit("a")["state"], "running")
        with self.assertRaises(HTTPException):
            jobs.status("another owner", "a")
        for i in range(130):
            jobs.append_log("a", "stderr", str(i))
        logs = jobs.logs("owner", "a", 0)
        self.assertTrue(logs["truncated"])
        self.assertEqual(len(logs["entries"]), 128)
        self.assertEqual(jobs.logs("owner", "a", 130)["entries"][0]["content"], "129")
        self.assertEqual((await jobs.cancel("owner", "b"))["state"], "cancelled")
        await jobs.cancel("owner", "a")
        await asyncio.sleep(0)
        self.assertEqual(submit("c")["state"], "running")
        self.assertTrue(submit("c")["queued"])
        await jobs.shutdown()
        restarted = BackgroundJobs(SimpleNamespace(db=db, runtime=runtime))
        self.addAsyncCleanup(restarted.shutdown)
        await restarted.collect(recover=True)
        self.assertEqual(restarted.status("owner", "c")["state"], "interrupted")
        runtime.release.set()
        await asyncio.gather(*restarted.workers.values())
        self.assertEqual(restarted.status("owner", "d")["result"]["exit_code"], 0)
        await restarted.discard("owner", "d", "session")
        with self.assertRaises(HTTPException):
            restarted.submit("owner", "session", "late", None, "echo late", "late")
        with self.assertRaises(HTTPException):
            restarted.submit("owner", "session", "d", None, "echo d", "d")


class BackgroundChat(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(os.getenv("MOEGAL_TEST_LIVE_SANDBOX") == "1", "未启用真实沙箱联调")
    async def test_live_background_sandbox(self) -> None:
        """通过真实节点执行短命令，使用独立测试库和一次性普通会话。"""
        live = live_cloud_settings()
        settings = await self.enterAsyncContext(test_services())
        pool = await self.enterAsyncContext(
            asyncpg.create_pool(settings.database.dsn.get_secret_value(), min_size=1)
        )
        await initialize(pool)
        client = await self.enterAsyncContext(filesystem_client(live.sandbox))
        gateway = await self.enterAsyncContext(filesystem_client(live.filesystem))
        queue = JobQueue(pool, ExecutorRegistry(lambda: client), lambda _: None)
        owner, session, turn = (str(uuid4()) for _ in range(3))
        jobs = RunJobs(queue, owner, session, turn, None, "test", "查看沙箱工作目录")
        try:
            receipt = await jobs.submit("pwd && printf 'sandbox-ok'", "验证后台沙箱")
            job = receipt["id"]
            async with asyncio.timeout(60):
                while (row := await queue.sync(job))["state"] in ACTIVE:
                    await asyncio.sleep(0.25)
            self.assertEqual((row["backend"], row["kind"]), ("sandbox", "shell"))
            result = await jobs.get_task_result(job)
            self.assertEqual(result["state"], "completed", result)
            self.assertEqual(result["result"]["stdout"].strip(), "/workspace\nsandbox-ok")
            logs = await queue.logs(owner, session, job)
            self.assertIn("sandbox-ok", "".join(entry["content"] for entry in logs["entries"]))
        finally:
            await pool.execute("UPDATE moegal_jobs SET discarded=true, cancel_requested=true WHERE session_id=$1", session)
            await queue.poll()
            # 任务终态可先于容器回收，等挂载标记释放后再删除一次性工作区。
            async with asyncio.timeout(30):
                while (cleanup := await gateway.delete(f"/sessions/{owner}/{session}")).status_code == 409:
                    await asyncio.sleep(0.2)
                cleanup.raise_for_status()
        self.assertFalse(await pool.fetchval("SELECT 1 FROM moegal_jobs WHERE session_id=$1", session))

    async def test_wait_reads_terminal_result_once_without_model_polling(self):
        settings = await self.enterAsyncContext(test_services())
        pool = await self.enterAsyncContext(asyncpg.create_pool(settings.database.dsn.get_secret_value(), min_size=1))
        await initialize(pool)
        store = ChatStore(pool)
        await store.install_guard()
        state = "running"
        owner, session, turn = (str(uuid4()) for _ in range(3))
        waiting = asyncio.Event()
        submitted = []
        model_calls = []

        def node(request):
            job_id = request.url.path.split("/")[-1]
            if request.method == "PUT":
                submitted.append(job_id)
            return httpx.Response(200, json={
                "id": job_id, "state": state, "queued": False, "created": 1,
                "started": 2, "admitted": 1,
                "result": {"stdout": "完成", "exit_code": 0} if state == "completed" else None,
            })

        client = await self.enterAsyncContext(httpx.AsyncClient(
            base_url="http://sandbox", transport=httpx.MockTransport(node)))
        queue = JobQueue(pool, ExecutorRegistry(lambda: client), lambda _: None)
        original_wait = queue.wait_terminal

        async def wait_terminal(*args, **kwargs):
            waiting.set()
            return await original_wait(*args, **kwargs)

        queue.wait_terminal = wait_terminal
        jobs = RunJobs(queue, owner, session, turn, None, "model", "完成后台工作")

        def respond(messages, info):
            model_calls.append(1)
            part = messages[-1].parts[-1]
            if isinstance(part, ToolReturnPart):
                if part.tool_name == "submit_command":
                    return ModelResponse(parts=[ToolCallPart("get_task_result", {
                        "job_id": part.content["id"], "wait": True, "timeout_seconds": 5,
                    })])
                self.assertEqual(part.content["state"], "completed")
                return ModelResponse(parts=[TextPart("已完成")])
            return ModelResponse(parts=[ToolCallPart("submit_command", {
                "command": "render", "description": "渲染",
            })])

        tools = prepare_tools(files=None, sandbox=client, owner=owner, executions=[], jobs=jobs)
        run = ChatRun(Agent(FunctionModel(respond)), owner, session, None,
                      ModelOption(id="model", name="Model"), None, tools, jobs)
        task = asyncio.create_task(run.reply("完成后台工作", Conversation(conversation_id=session)))
        try:
            await asyncio.wait_for(waiting.wait(), 10)
            self.assertEqual(len(model_calls), 2)
            state = "completed"
            await queue.sync(submitted[0])
            result = await asyncio.wait_for(task, 10)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(result.output, "已完成")
        self.assertEqual(len(model_calls), 3)
        self.assertFalse([p for m in result.new_messages() for p in m.parts if isinstance(p, TaskEvent)])
        await store.save(result, scope=owner)
        self.assertEqual(await pool.fetchval("SELECT delivered FROM moegal_jobs WHERE id=$1", submitted[0]), 2)

    async def test_search_scope_ranking_paging_and_local_date_boundaries(self):
        settings = await self.enterAsyncContext(test_services())
        pool = await self.enterAsyncContext(asyncpg.create_pool(settings.database.dsn.get_secret_value(), min_size=1))
        await initialize(pool)
        owner, session = str(uuid4()), str(uuid4())
        queue = JobQueue(pool, ExecutorRegistry(), lambda _: None)
        jobs = RunJobs(queue, owner, session, str(uuid4()), None, "test", "", timezone="Asia/Shanghai")
        start = datetime(2026, 11, 29, 16, tzinfo=UTC)  # Monday midnight in Shanghai.
        end = start + timedelta(days=7)
        ids = [str(uuid4()) for _ in range(15)]
        rows = [(job, owner, session, start, "导出女主", "RENDER --IDLE_%", "") for job in ids[:7]]
        rows.extend([
            (ids[7], owner, session, end - timedelta(seconds=1), "导出", "render", "女主 idle_%"),
            (ids[8], owner, session, end, "女主", "idle_%", ""),
            (ids[9], owner, session, start - timedelta(seconds=1), "女主", "idle_%", ""),
            (ids[10], owner, session, start, "女主", "idleAB", ""),
            (ids[11], str(uuid4()), session, start, "女主", "idle_%", ""),
            (ids[12], owner, str(uuid4()), start, "女主", "idle_%", ""),
            (ids[13], owner, session, start, "女主", "idle_%", ""),
            (ids[14], owner, session, start, "女主", "idle_%", ""),
        ])
        await pool.executemany("""INSERT INTO moegal_jobs(id,owner,session_id,created,description,command,prompt,
                                  turn_id,model,state,delivered) VALUES($1,$2,$3,$4,$5,$6,$7,'turn','test','completed',2)""", rows)
        await pool.execute("UPDATE moegal_jobs SET discarded=true WHERE id=$1", ids[13])
        await pool.execute("UPDATE moegal_jobs SET state='failed' WHERE id=$1", ids[14])
        await queue.hide_from_list(owner, session, ids[0])
        first = await jobs.search_tasks(["女主", "IDLE_%"], "completed", date(2026, 11, 30), date(2026, 12, 7))
        second = await jobs.search_tasks(cursor=first["next_cursor"])
        self.assertEqual(len(first["items"]), 5)
        self.assertIsNone(second["next_cursor"])
        self.assertEqual([r["id"] for r in first["items"] + second["items"]], sorted(ids[:7], reverse=True) + [ids[7]])
        self.assertEqual(first["items"][0]["created"], "2026-11-30T00:00:00+08:00")
        self.assertEqual(set(first["items"][0]), {"id", "state", "created", "description"})
        self.assertEqual((await jobs.search_tasks())["items"][0]["id"], ids[8])
        self.assertIn("error", await jobs.search_tasks(cursor="invalid"))
        self.assertIn("error", await jobs.search_tasks(["别的"], cursor=first["next_cursor"]))
        self.assertIn("error", await jobs.search_tasks(created_from=end, created_before=start))

        def search_after_midnight(messages, _info):
            result = next((p for p in messages[-1].parts if isinstance(p, ToolReturnPart)), None)
            if result:
                self.assertEqual([r["id"] for r in result.content["items"]], [ids[7]])
                return ModelResponse(parts=[TextPart("已核对")])
            return ModelResponse(parts=[ToolCallPart("search_tasks", {
                "keywords": ["IDLE_%", "女主"], "state": "completed",
                "created_from": "2026-11-30T00:00:00Z", "created_before": "2026-12-07"})])
        sandbox = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: self.fail(f"Unexpected sandbox action: {request.method}"))))
        async with prepare_tools(files=None, sandbox=sandbox, owner=owner, executions=[], jobs=jobs) as toolsets:
            answer = await Agent(FunctionModel(search_after_midnight)).run("按指定时间查找", toolsets=toolsets)
        self.assertEqual(answer.output, "已核对")

    async def test_read_saved_result_and_paged_logs_by_scoped_task_id(self):
        settings = await self.enterAsyncContext(test_services())
        pool = await self.enterAsyncContext(asyncpg.create_pool(settings.database.dsn.get_secret_value(), min_size=1))
        await initialize(pool)
        owner, session, job = (str(uuid4()) for _ in range(3))
        log_reads = []
        def node(req):
            self.assertEqual((req.method, req.url.path), ("GET", f"/jobs/{owner}/{job}/logs"))
            after = int(req.url.params["after"])
            log_reads.append(after)
            entries = [{"seq": i, "content": str(i)} for i in range(3, 9) if i > after]
            return httpx.Response(200, json={"entries": entries, "truncated": after < 2})

        client = await self.enterAsyncContext(httpx.AsyncClient(base_url="http://sandbox", transport=httpx.MockTransport(node)))
        queue = JobQueue(pool, ExecutorRegistry(lambda: client), lambda _: None)
        jobs = RunJobs(queue, owner, session, str(uuid4()), None, "test", "回查")
        await queue.register(
            JobRequest(job, owner, session, None, "shell", "导出动作", {"command": "render"}),
            tid=jobs.tid, model="test", prompt="导出",
        )
        snapshot = {"result": {"exit_code": 0, "stdout": "saved warning", "stderr": ""}}
        await pool.execute("UPDATE moegal_jobs SET state='completed', snapshot=$2, delivered=2 WHERE id=$1",
                           job, json.dumps(snapshot))
        def respond(messages, _):
            for part in messages[-1].parts:
                if isinstance(part, ToolReturnPart):
                    self.assertEqual(part.content["result"], snapshot["result"])
                    return ModelResponse(parts=[TextPart(part.content["result"]["stdout"])])
            return ModelResponse(parts=[ToolCallPart("get_task_result", {"job_id": job})])

        async with prepare_tools(files=None, sandbox=client, owner=owner, executions=[], jobs=jobs) as tools:
            result = await Agent(FunctionModel(respond)).run("上次导出有什么警告？", toolsets=tools)
        self.assertEqual(result.output, "saved warning")
        self.assertEqual(log_reads, [])
        for other_owner, other_session in [(str(uuid4()), session), (owner, str(uuid4()))]:
            other = RunJobs(queue, other_owner, other_session, jobs.tid, None, "test", "")
            for cursor in (None, 0):
                self.assertEqual(await other.get_task_result(job, cursor), {"error": "任务不存在。"})
        first = await jobs.get_task_result(job, 0)
        last = await jobs.get_task_result(job, first["next_after"])
        self.assertTrue(first["truncated"])
        self.assertIsNone(last["next_after"])
        self.assertEqual([e["seq"] for e in first["entries"] + last["entries"]], list(range(3, 9)))
        self.assertEqual(log_reads, [0, 6])

    async def test_chat_stop_confirms_remote_outcomes_and_retries_cleanup(self):
        await self.enterAsyncContext(test_services())
        foreground_started = asyncio.Event()
        online = True
        closed_shells = []
        states = {}
        calls = 0

        async def node(request):
            path = request.url.path
            if path.startswith("/jobs/"):
                job = path.split("/")[-1]
                if request.method == "PUT":
                    states[job] = "running" if not states else "queued"
                elif request.method == "DELETE":
                    if not online:
                        raise httpx.ConnectError("offline")
                    if states[job] != "completed":
                        states[job] = "cancelled"
                state = states[job]
                return httpx.Response(200, json={"id": job, "state": state, "queued": state == "queued",
                    "started": 1 if state == "running" else None, "result": {"stdout": "done"} if state == "completed" else None})
            if request.method == "PUT":
                foreground_started.set()
                await asyncio.Event().wait()
            if not online:
                raise httpx.ConnectError("offline")
            closed_shells.append(path)
            return httpx.Response(204)

        async def stream(messages, info):
            nonlocal calls
            calls += 1
            if calls == 1:
                yield {i: DeltaToolCall(name="submit_command", tool_call_id=f"job-{i}",
                       json_args=json.dumps({"command": f"sleep {30+i}", "description": f"后台等待 {i}"})) for i in range(2)}
            elif calls == 2:
                yield "前台也开始执行。"
                yield {0: DeltaToolCall(name="run_command", tool_call_id="fg", json_args='{"command":"sleep 20"}')}
            else:
                yield "完成"

        async def pause_monitor(_):
            await asyncio.Event().wait()
        self.enterContext(patch("moegal_factory.app.monitor_jobs", pause_monitor))
        self.enterContext(patch("moegal_factory.app.create_provider"))
        self.enterContext(patch("moegal_factory.app.create_agent", return_value=Agent(FunctionModel(stream_function=stream))))
        self.enterContext(patch("moegal_factory.app.create_title_agent", return_value=Agent(FunctionModel(
            lambda *_: ModelResponse(parts=[TextPart("等待任务")])))))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        manager = app.state.sessions
        manager.sandbox = await self.enterAsyncContext(httpx.AsyncClient(base_url="http://node", transport=httpx.MockTransport(node)))
        client = await self.enterAsyncContext(httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app)))
        (await client.post("/auth/register", json={"username": "tester", "password": "test-password"})).raise_for_status()
        path = "/sessions/" + str(uuid4())
        (await client.put(path + "/turns/" + str(uuid4()), json={"message": "开始", "create_session": True})).raise_for_status()
        await asyncio.wait_for(foreground_started.wait(), 30)
        self.assertEqual(set(states.values()), {"running", "queued"})
        online = False
        stop_url = path + "/stops/" + str(uuid4())
        self.assertEqual((await client.put(stop_url)).json()["outcome"], "stopping")
        await asyncio.gather(*manager._workers, return_exceptions=True)
        await manager.jobs.poll()
        await manager.reconcile_stops()
        self.assertEqual((await client.put(stop_url)).json()["outcome"], "stopping")
        online = True
        await manager.jobs.poll()
        await manager.reconcile_stops()
        self.assertTrue(closed_shells)
        self.assertEqual((await client.put(stop_url)).json()["outcome"], "stopped")
        await manager.poll_jobs(app.state.agent, app.state.catalog)
        turn, = (await client.get(path)).json()["turns"]
        self.assertEqual((turn["error"], turn["executions"][0]["status"]), ("user_stopped", "interrupted"))
        self.assertEqual([job["state"] for job in turn["tasks"]], ["cancelled", "cancelled"])
        self.assertEqual(calls, 2)

        # 页面仍显示运行中，但沙箱在确认之前自然完成，不能把它记为“用户中止”。
        key, tid, job = (str(uuid4()) for _ in range(3))
        other = "/sessions/" + key
        await client.put(other + "/turns/" + tid, json={"message": "另一个聊天", "create_session": True})
        await asyncio.gather(*manager._workers)
        owner = (await client.get("/auth/me")).json()["id"]
        await manager.jobs.register(
            JobRequest(job, owner, key, None, "shell", "已完成的等待", {"command": "sleep 1"}),
            tid=tid, model="deepseek::deepseek-flash", prompt="任务",
        )
        await manager.jobs.sync(job)
        states[job] = "completed"
        other_stop = other + "/stops/" + str(uuid4())
        await client.put(other_stop)
        await manager.jobs.poll()
        await manager.reconcile_stops()
        self.assertEqual((await client.put(other_stop)).json()["outcome"], "finished")
        self.assertFalse((await client.get(other)).json()["turns"][0]["tasks"][0]["ended_by_user"])

    async def test_mixed_call_order_during_stream_and_after_save(self):
        await self.enterAsyncContext(test_services())
        command_started, release = asyncio.Event(), asyncio.Event()
        async def node(request):
            if request.url.path.startswith("/jobs/"):
                return httpx.Response(404, json={"detail": "Not Found"})
            if request.method == "PUT":
                command_started.set()
                await release.wait()
                return httpx.Response(200, json={"status": "completed", "stdout": "ok", "exit_code": 0})
            return httpx.Response(204)

        requests = 0
        receipts = []
        async def stream(messages, info):
            nonlocal requests
            requests += 1
            if requests == 1:
                yield "先提交后台任务。"
                yield {i: DeltaToolCall(name="submit_command", tool_call_id=f"job-{i}",
                       json_args=json.dumps({"description": f"后台 {i}", "command": f"echo {i}"})) for i in (0, 1)}
            elif requests == 2:
                receipts.extend(p.content for m in messages for p in m.parts if isinstance(p, ToolReturnPart))
                yield "改用前台。"
                yield {0: DeltaToolCall(name="run_command", tool_call_id="fg", json_args='{"command": "echo ok"}')}
            else:
                yield "最终答复。"

        self.enterContext(patch("moegal_factory.app.create_provider"))
        self.enterContext(patch("moegal_factory.app.create_agent", return_value=Agent(FunctionModel(stream_function=stream))))
        self.enterContext(patch("moegal_factory.app.create_title_agent", return_value=Agent(FunctionModel(
            lambda *_: ModelResponse(parts=[TextPart("测试任务")])))))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        manager = app.state.sessions
        manager.sandbox = await self.enterAsyncContext(httpx.AsyncClient(base_url="http://node", transport=httpx.MockTransport(node)))
        client = await self.enterAsyncContext(httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app)))
        (await client.post("/auth/register", json={"username": "tester", "password": "test-password"})).raise_for_status()
        path = "/sessions/" + str(uuid4())
        (await client.put(path + "/turns/" + str(uuid4()), json={"message": "测试", "create_session": True})).raise_for_status()
        try:
            await asyncio.wait_for(command_started.wait(), timeout=30)
            live, = (await client.get(path)).json()["turns"]
        finally:
            release.set()
        await asyncio.gather(*manager._workers)
        saved, = (await client.get(path)).json()["turns"]
        self.assertEqual([t["notice"] for t in live["tasks"]], [t["notice"] for t in saved["tasks"]])
        for task in saved["tasks"]:
            notice = task["notice"]
            self.assertEqual(notice["turn_id"], saved["id"])
            self.assertIn(notice["activity_index"], (1, 2))
            self.assertEqual(notice["text_offset"], 0)
        self.assertEqual(live["status"], "streaming")
        self.assertEqual(saved["assistant"], "最终答复。")
        self.assertEqual(len(receipts), 2)
        rows = (await client.get(path + "/trajectory")).json()["items"]
        submitted = {r["job"] for r in rows if r["kind"] == "tool" and r["label"] == "submit_command"}
        ended = {r["job"] for r in rows if r["kind"] == "job" and r["job_state"] == "failed"}
        notices = {r["id"]: r["job"] for r in rows if r["label"] == "后台任务通知"}
        injected = {notices[c["id"]] for r in rows for c in r.get("contexts", []) if c["id"] in notices}
        self.assertEqual(submitted, {r["id"] for r in receipts})
        self.assertEqual(ended, submitted)
        self.assertEqual(injected, submitted)
        for receipt in receipts:
            self.assertIn("后台任务提交接口", receipt["error"])
            self.assertIn("404", receipt["error"])
        # Replay a pre-fix turn, whose foreground metadata contained all preceding text.
        key = path.split("/")[-1]
        record = await manager.store.read_record(key)
        entries = await manager.store.read_history(record.head_id)
        for entry in entries:
            if isinstance(entry.message, ModelResponse) and entry.message.metadata and "moegal_activity" in entry.message.metadata:
                entry.message.metadata.pop("moegal_activity")
                entry.message.metadata["moegal_executions"][0]["preamble"] = "先提交后台任务。改用前台。"
        legacy, = session_detail(record, entries, session_summary(record, {}, []), {}).turns
        self.assertEqual([item.model_dump() for item in legacy.activity], saved["activity"])
        await manager.jobs.pool.execute("UPDATE moegal_jobs SET notice=NULL WHERE session_id=$1", key)
        restored, = (await client.get(path)).json()["turns"]
        for task in restored["tasks"]:
            self.assertEqual(task["notice"]["turn_id"], saved["id"])
            self.assertEqual(task["notice"]["activity_index"], 2)
        for turn in (live, saved):
            items = turn["activity"]
            self.assertEqual([(a["kind"], a["preamble"]) for a in items],
                             [("task", "先提交后台任务。"), ("task", ""), ("command", "改用前台。")])
            self.assertEqual([a["id"] for a in items], [r["id"] for r in receipts] + [turn["executions"][0]["id"]])
            self.assertTrue(all(t["result"]["phase"] == "submit" for t in turn["tasks"]))

    async def test_completion_is_visible_before_dependent_text_and_keeps_its_position_after_reload(self):
        await self.enterAsyncContext(test_services())
        inspect_result, release = asyncio.Event(), asyncio.Event()
        state = "running"

        def node(request):
            return httpx.Response(200, json=dict(state=state, queued=False, admitted=1, started=2,
                result={"stdout": "done", "exit_code": 0} if state == "completed" else None))

        requests = 0
        async def stream(messages, _):
            nonlocal requests, state
            requests += 1
            if requests == 1:
                yield {0: DeltaToolCall(name="submit_command", tool_call_id="task", json_args='{"description":"导出","command":"render"}')}
            elif requests == 2:
                yield "我来看看🎨"
                state = "completed"
                yield {0: DeltaToolCall(name="list_tasks", tool_call_id="list", json_args="{}")}
            else:
                self.assertIn("done", repr(messages[-1].parts))
                inspect_result.set()
                await release.wait()
                yield "导出成功。"

        self.enterContext(patch("moegal_factory.app.create_provider"))
        self.enterContext(patch("moegal_factory.app.create_agent", return_value=Agent(FunctionModel(stream_function=stream))))
        self.enterContext(patch("moegal_factory.app.create_title_agent", return_value=Agent(FunctionModel(
            lambda *_: ModelResponse(parts=[TextPart("导出")])))))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        manager = app.state.sessions
        manager.sandbox = await self.enterAsyncContext(httpx.AsyncClient(base_url="http://node", transport=httpx.MockTransport(node)))
        client = await self.enterAsyncContext(httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app)))
        (await client.post("/auth/register", json={"username": "tester", "password": "test-password"})).raise_for_status()
        session, tid = uuid4(), str(uuid4())
        path = f"/sessions/{session}"
        (await client.put(path + "/turns/" + tid, json={"message": "开始", "create_session": True})).raise_for_status()
        try:
            await asyncio.wait_for(inspect_result.wait(), 20)
            owner = (await client.get("/auth/me")).json()["id"]
            stream_events = manager.events(session, owner)
            try:
                snapshot = json.loads((await anext(stream_events)).removeprefix("data: "))
            finally:
                await stream_events.aclose()
            turn, = snapshot["session"]["turns"]
            self.assertEqual(turn["assistant"], "我来看看🎨")
            notice = turn["tasks"][0]["notice"]
            self.assertEqual((notice["turn_id"], notice["activity_index"], notice["text_offset"]), (tid, 1, len(turn["assistant"])))
        finally:
            release.set()
        await asyncio.gather(*manager._workers)
        saved, = (await client.get(path)).json()["turns"]
        self.assertEqual(saved["tasks"][0]["notice"], notice)
        self.assertEqual(saved["assistant"], "我来看看🎨导出成功。")

    async def test_lost_receipt_retries_same_job_and_fast_result_reaches_next_model_request(self):
        settings = await self.enterAsyncContext(test_services())
        pool = await self.enterAsyncContext(asyncpg.create_pool(settings.database.dsn.get_secret_value(), min_size=1))
        await initialize(pool)
        store = ChatStore(pool)
        await store.install_guard()
        ids = []
        def node(req):
            if req.method == "PUT":
                ids.append(req.url.path)
                if len(ids) == 1:
                    raise httpx.ReadTimeout("lost reply")
            done = req.method == "GET"
            return httpx.Response(200, json=dict(id=req.url.path.split("/")[-1], state="completed" if done else "starting",
                queued=False, admitted=1, started=2 if done else None, result={"stdout": "verified"} if done else None))
        client = await self.enterAsyncContext(httpx.AsyncClient(base_url="http://sandbox", transport=httpx.MockTransport(node)))
        owner, key, tid = (str(uuid4()) for _ in range(3))
        jobs = RunJobs(JobQueue(pool, ExecutorRegistry(lambda: client), lambda _: None), owner, key, tid, None, "model", "开始")
        receipts = []
        def respond(messages, _):
            for part in messages[-1].parts:
                if isinstance(part, ToolReturnPart):
                    receipts.append(part.content)
                    self.assertIn("verified", repr(messages[-1].parts))
                    return ModelResponse(parts=[TextPart("已完成")])
            return ModelResponse(parts=[ToolCallPart("submit_command", {"command": "build", "description": "构建"})])
        agent = Agent(FunctionModel(respond))
        tools = prepare_tools(files=None, sandbox=client, owner=owner, executions=[], jobs=jobs)
        run = ChatRun(agent, owner, key, None, ModelOption(id="test", name="Test"), None, tools, jobs)
        result = await run.reply("开始", Conversation(conversation_id=key))
        self.assertEqual(len(ids), 2)
        self.assertEqual(ids[0], ids[1])
        self.assertEqual(receipts, [{"id": ids[0].split("/")[-1], "message": "已提交"}])
        self.assertEqual([p.stage for m in result.new_messages() for p in m.parts if isinstance(p, TaskEvent)], [2])
        await store.save(result, scope=owner)
        self.assertEqual(await pool.fetchval("SELECT delivered FROM moegal_jobs"), 2)

    async def test_queue_progress_promotion_and_idle_result_without_browser(self):
        await self.enterAsyncContext(test_services())
        state = "queued"
        lose_stop_receipt = False
        job_ids, projects, receipts, events, progress = [], [], [], [], []
        wake_efforts = []
        wake_started, release_wake = asyncio.Event(), asyncio.Event()
        def node(req):
            nonlocal state, lose_stop_receipt
            job = req.url.path.split("/")[-1]
            if job == "logs":
                return httpx.Response(200, json={"entries": [dict(seq=1, at=1, stream="stdout", content="step two")],
                                                 "truncated": False})
            if req.method == "PUT":
                job_ids.append(job)
                projects.append(json.loads(req.content)["project"])
            if req.method == "DELETE" and state in {"queued", "running"}:
                state = "cancelled"
                if lose_stop_receipt:
                    lose_stop_receipt = False
                    raise httpx.ReadTimeout("lost stop receipt")
            return httpx.Response(200, json=dict(id=job, state=state, queued=True, created=1,
                admitted=None if state == "queued" else 2, started=None if state == "queued" else 3,
                result={"stdout": "render finished", "exit_code": 0} if state == "completed" else None))

        def respond(messages, info):
            current = messages[-1].parts
            updates = []
            for part in current:
                content = getattr(part, "content", None)
                if isinstance(content, list) and content[0].content.startswith("<background_task "):
                    frame = fromstring("".join(item.content for item in content))
                    updates.append((frame.attrib["job_id"], int(frame.attrib["stage"]), json.loads(frame.text)))
            if updates:
                events.extend(updates)
                return ModelResponse(parts=[TextPart("已提交" if updates[-1][1] == 1 else "处理完毕")])
            part = current[-1]
            if isinstance(part, ToolReturnPart):
                if part.tool_name == "submit_command":
                    receipts.append(part.content)
                    return ModelResponse(parts=[TextPart(part.content["message"])])
                progress.append(part.content)
                return ModelResponse(parts=[TextPart("已查进度")])
            self.assertIsInstance(part, UserPromptPart)
            tool = ToolCallPart("submit_command", {"command": "render", "description": "渲染"}) if part.content == "开始" else ToolCallPart("list_tasks", {})
            return ModelResponse(parts=[tool])

        async def stream(messages, info):
            for part in respond(messages, info).parts:
                if isinstance(part, ToolCallPart):
                    yield {0: DeltaToolCall(name=part.tool_name, json_args=json.dumps(part.args), tool_call_id=part.tool_call_id)}
                else:
                    if part.content == "处理完毕":
                        wake_efforts.append(info.model_settings.get("openai_reasoning_effort"))
                        wake_started.set()
                        await release_wake.wait()
                    yield part.content

        agent = Agent(FunctionModel(respond, stream_function=stream))
        self.enterContext(patch("moegal_factory.app.create_provider"))
        self.enterContext(patch("moegal_factory.app.create_agent", return_value=agent))
        self.enterContext(patch("moegal_factory.app.create_title_agent", return_value=Agent(FunctionModel(
            lambda messages, info: ModelResponse(parts=[TextPart("渲染任务")])))))
        async def pause_monitor(app):
            await asyncio.Event().wait()
        self.enterContext(patch("moegal_factory.app.monitor_jobs", pause_monitor))
        sandbox = await self.enterAsyncContext(httpx.AsyncClient(base_url="http://sandbox", transport=httpx.MockTransport(node)))
        client = await self.enterAsyncContext(httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app)))
        session_id, tid = str(uuid4()), str(uuid4())
        path = "/sessions/" + session_id
        async with app.router.lifespan_context(app):
            app.state.sessions.sandbox = sandbox
            (await client.post("/auth/register", json={"username": "tester", "password": "test-password"})).raise_for_status()
            choice = app.state.catalog.default_option.model_copy(update={
                "effort": EffortOptions(supported_levels=("low", "max")),
            })
            with patch.object(app.state.catalog, "find", return_value=choice):
                (await client.put(path + "/turns/" + tid, json={
                    "message": "开始", "create_session": True, "reasoning_effort": "max",
                })).raise_for_status()
            await asyncio.gather(*app.state.sessions._workers)
            self.assertEqual(receipts, [{"id": job_ids[0], "message": "正在排队"}])
            detail = (await client.get(path)).json()
            self.assertEqual(detail["turns"][0]["tasks"][0]["state"], "queued")
            self.assertTrue(detail["tasks_pending"])
            (await client.post("/chat", json={"session_id": session_id, "message": "进度"})).raise_for_status()
            self.assertEqual(progress[-1]["排队中"][0]["id"], job_ids[0])
            state = "running"
            # The next model request must see promotion, even before the periodic monitor runs.
            (await client.post("/chat", json={"session_id": session_id, "message": "看看"})).raise_for_status()
            self.assertEqual([stage for _, stage, _ in events], [1])
            immediate = await client.put(path + "/turns/" + str(uuid4()), json={"message": "进度"})
            self.assertFalse(immediate.json()["queued_messages"])
            await asyncio.gather(*app.state.sessions._workers)
            self.assertEqual(progress[-1]["执行中"][0]["recent_output"][0]["content"], "step two")
        state = "completed"
        async with app.router.lifespan_context(app):
            manager = app.state.sessions
            manager.sandbox = sandbox
            await manager.poll_jobs(None, None)
            prior = (await client.get(path)).json()
            notice = prior["turns"][0]["tasks"][0]["notice"]
            self.assertIsNone(notice["turn_id"])
            self.assertEqual([stage for _, stage, _ in events], [1])
            await manager.poll_jobs(app.state.agent, app.state.catalog)
            await asyncio.wait_for(wake_started.wait(), 10)
            try:
                for prompt in ["完成后再问一次", "最后的问题"]:
                    receipt = await client.put(path + "/turns/" + str(uuid4()), json={"message": prompt})
                    self.assertEqual(receipt.json()["queued_messages"][-1]["user"], prompt)
                    self.assertTrue(receipt.json()["turns"][-1]["task_update"])
            finally:
                release_wake.set()
            await client.get(path + "/events")
            await manager.poll_jobs(app.state.agent, app.state.catalog)
            self.assertFalse(manager._workers)
            detail = (await client.get(path)).json()
            self.assertFalse(detail["tasks_pending"])
            self.assertEqual(detail["turns"][0]["tasks"][0]["notice"], notice)
            self.assertEqual(wake_efforts, ["max"])
            self.assertEqual(detail["turns"][-3]["model"]["reasoning_effort"], "max")
            self.assertLessEqual(notice["at"], detail["turns"][-1]["created_at"])
            self.assertEqual([(t["assistant"], t["task_update"]) for t in detail["turns"][-3:]],
                             [("处理完毕", True), ("已查进度", False), ("已查进度", False)],
                             [(t["user"], t["assistant"], t["task_update"], t["created_at"]) for t in detail["turns"]])
            self.assertEqual([t["user"] for t in detail["turns"][-2:]], ["完成后再问一次", "最后的问题"])
            self.assertEqual([stage for _, stage, _ in events], [1, 2])
            self.assertEqual(events[-1][2]["result"]["stdout"], "render finished")
            self.assertEqual(len(job_ids), 1)
            other_path = "/sessions/" + str(uuid4()) + "/tasks/" + job_ids[0]
            self.assertEqual((await client.delete(other_path)).status_code, 404)
            self.assertEqual((await client.delete(other_path + "/list-entry")).status_code, 404)
            self.assertEqual((await client.get(other_path + "/logs")).status_code, 404)
            for initial, natural_finish in [("queued", False), ("running", False), ("running", True)]:
                state = initial
                (await client.put(path + "/turns/" + str(uuid4()), json={"message": "开始"})).raise_for_status()
                await asyncio.gather(*manager._workers)
                job = job_ids[-1]
                task_path = path + "/tasks/" + job
                self.assertEqual((await client.delete(task_path + "/list-entry")).status_code, 409)
                if natural_finish:
                    state = "completed"  # The node finishes while the confirmation dialog is open.
                lose_stop_receipt = initial == "queued"
                stop = (await client.delete(task_path)).json()
                if initial == "queued":
                    self.assertTrue(stop["cancel_requested"])
                    self.assertFalse(stop["ended_by_user"])
                    await manager.poll_jobs(None, None)
                    stop = (await client.delete(task_path)).json()
                self.assertEqual(stop["state"], "completed" if natural_finish else "cancelled")
                self.assertEqual(stop["ended_by_user"], not natural_finish)
                self.assertFalse(stop["list_hidden"])
                self.assertEqual((await client.delete(task_path)).json(), stop)
                for _ in range(2):
                    self.assertEqual((await client.delete(task_path + "/list-entry")).status_code, 204)
                view = (await client.get(path)).json()
                task = next(t for turn in view["turns"] for t in turn["tasks"] if t["id"] == job)
                self.assertTrue(task["list_hidden"])
                self.assertIsNotNone(task["notice"])
                self.assertEqual((await client.get(task_path + "/logs")).status_code, 200)
                await manager.poll_jobs(app.state.agent, app.state.catalog)
                await asyncio.gather(*manager._workers)
                await manager.poll_jobs(app.state.agent, app.state.catalog)
                outcome, = [value for jid, stage, value in events if jid == job and stage == 2]
                self.assertEqual(outcome.get("ended_by"), None if natural_finish else "user")
                self.assertIsNone(wake_efforts[-1])
            (await client.delete(path)).raise_for_status()
            self.assertFalse(await manager.jobs.pool.fetch("SELECT id FROM moegal_jobs"))
            state = "queued"
            project = (await client.post("/workspaces", json={"name": "预览"})).json()["id"]
            project_path = "/sessions/" + str(uuid4())
            (await client.put(project_path + "/turns/" + str(uuid4()), json={
                "message": "开始", "create_session": True, "workspace_id": project})).raise_for_status()
            await asyncio.gather(*manager._workers)
            self.assertEqual(projects, [None] * 4 + [project])
            (await client.delete("/workspaces/" + project)).raise_for_status()
            await manager.poll_jobs(app.state.agent, app.state.catalog)
            self.assertEqual(state, "cancelled")
            self.assertFalse(manager._workers)
            self.assertFalse(await manager.jobs.pool.fetch("SELECT id FROM moegal_jobs"))
            self.assertEqual((await client.get(project_path)).status_code, 404)

