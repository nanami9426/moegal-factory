"""双实例集成测试。通过真实的本机网关访问云端应用，两侧使用独立的表和目录。"""

import asyncio
import json
import unittest
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import asyncpg
import httpx
from pydantic import ValidationError
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from moegal_factory.app import create_app
from moegal_factory.auth.routes import CLOUD_COOKIE, LOCAL_COOKIE
from moegal_factory.config import Runtime, Settings
from moegal_factory.database import claim_database, harness_pool
from moegal_factory.profiles import profile_path
from moegal_factory.storage.sqlite import SQLitePool, sqlite_pool
from tests.services import local_settings, test_database, test_services

LOCAL = "/api/local"
CLOUD = "/api/cloud"
ORIGIN = "http://127.0.0.1:5000"
LOGIN = {"Origin": ORIGIN, "X-Moegal-Local": "1"}
CREDENTIALS = {"username": "tester", "password": "test-password"}


class RuntimeSettings(unittest.TestCase):
    def test_profile_selection_and_wrong_mode(self) -> None:
        with TemporaryDirectory() as folder, patch("moegal_factory.profiles.ROOT", Path(folder)):
            self.assertEqual(profile_path().name, "harness.local.toml")
            path = profile_path("cloud")
            path.write_text('[runtime]\nmode="local"\n[database]\ndsn="unused"\n', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "cloud"):
                Settings.load("cloud")
            self.assertEqual(profile_path(), path)
            (Path(folder) / "harness.toml").touch()
            self.assertEqual(profile_path().name, "harness.toml")
            profile_path("local").touch()
            self.assertEqual(profile_path(), profile_path("local"))

    def test_conflicting_services_are_rejected(self) -> None:
        for values in (
            {"server": {"host": "0.0.0.0"}},
            {"filesystem": {"token": "not-local"}},
            {"sandbox": {"enabled": True, "token": "not-local"}},
            {"mcp": {"servers": {"remote": {
                "transport": "streamable_http", "url": "https://service.test", "environment": "sandbox",
            }}}},
        ):
            with self.subTest(values=values), self.assertRaises(ValidationError):
                Settings(runtime={"mode": "local"}, **values)
        for url in ("http://external.test", "https://user@service.test", "https://service.test/path",
                    "http://localhost:5000", "https://service.test?forward=yes"):
            with self.subTest(url=url), self.assertRaises(ValidationError):
                Settings(runtime={"mode": "local", "cloud_url": url})
        with self.assertRaises(ValidationError):
            Runtime(mode="cloud", cloud_url="https://service.test")


class DatabaseOwnership(unittest.IsolatedAsyncioTestCase):
    async def test_unmarked_legacy_tables_are_never_claimed_by_new_modes(self) -> None:
        dsn = await self.enterAsyncContext(test_database())
        db = await asyncpg.connect(dsn)
        self.addAsyncCleanup(db.close)
        await db.execute("CREATE TABLE users (id text PRIMARY KEY)")
        with self.assertRaisesRegex(ValueError, "旧业务库"):
            async with claim_database(dsn, "cloud"):
                self.fail()
        with self.assertRaisesRegex(ValueError, "SQLite"):
            async with claim_database(dsn, "local"):
                self.fail()
        self.assertIsNone(await db.fetchval("SELECT to_regclass('moegal_runtime')"))

    async def test_cloud_tables_cannot_be_claimed_by_legacy_mode(self) -> None:
        dsn = await self.enterAsyncContext(test_database())
        async with claim_database(dsn, "cloud"):
            pass
        with self.assertRaisesRegex(ValueError, "数据库属于 cloud"):
            async with claim_database(dsn, None):
                self.fail()

    async def test_pool_rechecks_ownership_after_a_dropped_lease(self) -> None:
        dsn = await self.enterAsyncContext(test_database())
        leases: list[asyncpg.Connection] = []

        @asynccontextmanager
        async def capture(dsn: str, mode: str) -> AsyncIterator[asyncpg.Connection]:
            async with claim_database(dsn, mode) as conn:
                leases.append(conn)
                yield conn

        with patch("moegal_factory.storage.postgres.claim_database", capture):
            async with harness_pool(dsn, "cloud") as pool:
                await leases[0].close()
                async with claim_database(dsn, "cloud"):
                    with self.assertRaisesRegex(ConnectionError, "调度权"):
                        await pool.fetchval("SELECT 1")
                self.assertEqual(await asyncio.gather(*(pool.fetchval("SELECT 1") for _ in range(3))), [1, 1, 1])
                self.assertEqual(len(leases), 2)


class IndependentHarnesses(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        folder = Path(self.enterContext(TemporaryDirectory()))
        cloud = await self.enterAsyncContext(test_services())
        cloud.runtime = Runtime(mode="cloud", web=False)
        local = local_settings(folder, model=cloud.model, cloud_url="http://127.0.0.1:5100")
        self.path = Path(local.database.path)
        self.dsn = cloud.database.dsn.get_secret_value()
        self.done = False
        self.job_ids: list[str] = []

        def node(req: httpx.Request) -> httpx.Response:
            job = req.url.path.split("/")[-1]
            if req.method == "PUT":
                self.job_ids.append(job)
            return httpx.Response(200, json={
                "id": job, "state": "completed" if self.done else "running", "queued": False,
                "created": 1, "admitted": 2, "started": 3,
                "result": {"stdout": "ok", "exit_code": 0} if self.done else None,
            })

        def reply(messages, info):
            return ModelResponse(parts=[TextPart("测试标题")])

        async def stream(messages, info):
            part = messages[-1].parts[-1]
            if isinstance(part, UserPromptPart) and part.content == "提交渲染":
                call = ToolCallPart("submit_command", {"command": "render", "description": "渲染"})
                yield {0: DeltaToolCall(name=call.tool_name, json_args=json.dumps(call.args), tool_call_id=call.tool_call_id)}
            else:
                yield "已处理"

        self.enterContext(patch("moegal_factory.app.create_provider"))
        self.enterContext(patch("moegal_factory.app.create_agent", side_effect=lambda catalog: Agent(
            FunctionModel(reply, stream_function=stream),
        )))
        self.enterContext(patch("moegal_factory.app.create_title_agent", side_effect=lambda catalog: Agent(
            FunctionModel(reply),
        )))
        self.cloud = create_app(cloud)
        self.local = create_app(local)
        await self.enterAsyncContext(self.cloud.router.lifespan_context(self.cloud))
        self.cloud.state.sessions.sandbox = await self.enterAsyncContext(
            httpx.AsyncClient(base_url="http://sandbox.test", transport=httpx.MockTransport(node))
        )
        self.local_stack = await self.enterAsyncContext(AsyncExitStack())
        await self.local_stack.enter_async_context(self.local.router.lifespan_context(self.local))
        self.local.state.cloud_transport = httpx.ASGITransport(app=self.cloud)
        self.browser = await self.enterAsyncContext(httpx.AsyncClient(
            base_url=ORIGIN, transport=httpx.ASGITransport(app=self.local),
        ))

    async def login(self) -> tuple[str, str]:
        local = await self.browser.post(LOCAL + "/auth/local-session", headers=LOGIN)
        remote = await self.browser.post(CLOUD + "/auth/register", json=CREDENTIALS)
        return local.raise_for_status().json()["id"], remote.raise_for_status().json()["id"]

    async def test_mode_and_single_dispatcher_checked_before_recovery(self) -> None:
        self.assertIsInstance(self.local.state.auth.pool, SQLitePool)
        self.assertIsInstance(self.cloud.state.auth.pool, asyncpg.Pool)
        with self.assertRaisesRegex(ValueError, "已有 Harness"):
            async with sqlite_pool(self.path):
                self.fail()
        with self.assertRaisesRegex(ValueError, "已有 Harness"):
            async with claim_database(self.dsn, "cloud"):
                self.fail()
        await self.local_stack.aclose()
        async with sqlite_pool(self.path) as db:
            self.assertEqual(await db.fetchval("SELECT mode FROM moegal_runtime"), "local")
        mode = await self.cloud.state.auth.pool.fetchval("SELECT mode FROM moegal_runtime")
        self.assertEqual(mode, "cloud")

    async def test_login_separation_and_explicit_local_bootstrap(self) -> None:
        client = self.browser
        self.assertEqual((await client.get("/auth/runtime")).json(), {"mode": "local", "cloud_configured": True})
        self.assertEqual((await client.get(CLOUD + "/auth/me")).status_code, 401)
        self.assertEqual((await client.get(LOCAL + "/sessions")).status_code, 401)
        for extra in ({}, {"Origin": "https://untrusted.test"}, {"Host": "invalid.test"}):
            headers = {**LOGIN, **extra} if extra else {}
            self.assertEqual((await client.post(LOCAL + "/auth/local-session", headers=headers)).status_code, 403)
        self.assertEqual((await client.post(LOCAL + "/auth/register", json=CREDENTIALS)).status_code, 403)
        local_id, cloud_id = await self.login()
        self.assertNotEqual(local_id, cloud_id)
        self.assertIn(LOCAL_COOKIE, client.cookies)
        self.assertNotIn(CLOUD_COOKIE, client.cookies)
        self.assertEqual((await client.get(CLOUD + "/auth/me")).json()["id"], cloud_id)
        self.assertEqual((await client.get(CLOUD + "/auth/me?as_user=" + local_id)).status_code, 401)
        self.assertEqual((await client.get(LOCAL + "/auth/me?as_user=" + cloud_id)).status_code, 401)
        stale = await client.post(CLOUD + "/auth/logout", headers={"X-Moegal-User": str(uuid4())})
        self.assertEqual(stale.status_code, 401)
        self.assertEqual((await client.get(CLOUD + "/auth/me")).json()["id"], cloud_id)
        self.assertEqual((await client.post(CLOUD + "/auth/local-session", headers=LOGIN)).status_code, 404)
        self.assertEqual((await client.post(CLOUD + "/auth/logout", headers={"Origin": "https://other.test"})).status_code, 403)
        async with httpx.AsyncClient(base_url=ORIGIN, transport=httpx.ASGITransport(app=self.local)) as second:
            self.assertEqual((await second.post(LOCAL + "/auth/local-session", headers=LOGIN)).json()["id"], local_id)
            self.assertEqual((await second.get(CLOUD + "/auth/me")).status_code, 401)
        self.assertEqual((await client.post(CLOUD + "/auth/logout")).status_code, 204)
        self.assertEqual((await client.get(CLOUD + "/auth/me")).status_code, 401)
        self.assertEqual((await client.get(LOCAL + "/auth/me")).json()["id"], local_id)
        self.assertEqual((await client.post(CLOUD + "/auth/login", json=CREDENTIALS)).json()["id"], cloud_id)

    async def test_fixed_locations_and_independent_uploads(self) -> None:
        await self.login()
        self.assertIsNone(self.cloud.state.workspaces.local_client)
        self.assertFalse(self.cloud.state.sessions.windows_available())
        self.assertIsNone(self.local.state.workspaces.client)
        self.assertIsNone(self.local.state.sessions.sandbox)
        client = self.browser
        idem = {"Idempotency-Key": str(uuid4())}
        for base, environment, other in ((LOCAL, "windows", "sandbox"), (CLOUD, "sandbox", "windows")):
            wrong = {"execution_environment": other}
            status = base + "/auth/execution-environment"
            self.assertEqual((await client.get(status)).json()["environment"], environment)
            self.assertEqual((await client.put(status, json={"environment": other})).status_code, 409)
            self.assertEqual((await client.post(base + "/chat", json={"message": "x", **wrong})).status_code, 409)
            workspace = base + "/workspaces"
            self.assertEqual((await client.post(workspace, json={"name": "无效", **wrong})).status_code, 409)
            draft = base + "/uploads/drafts?name=a.txt&size=3"
            self.assertEqual((await client.post(draft + "&execution_environment=" + other, content=b"abc")).status_code, 409)
            upload = (await client.post(draft, content=b"abc", headers=idem)).raise_for_status().json()
            self.assertEqual(upload["execution_environment"], environment)
            project = (await client.post(workspace, json={"name": "同名"}, headers=idem)).raise_for_status().json()
            self.assertEqual(project["execution_environment"], environment)
            files = workspace + "/" + project["id"]
            created = await client.post(files + "/files?path=test.txt&size=6", content=b"abcdef")
            self.assertEqual(created.status_code, 201, created.text)
            partial = await client.get(files + "/download?path=test.txt", headers={"Range": "bytes=1-3"})
            self.assertEqual((partial.status_code, partial.content), (206, b"bcd"))
            self.assertEqual(partial.headers["content-range"], "bytes 1-3/6")
            self.assertEqual((await client.head(files + "/download?path=test.txt")).headers["content-length"], "6")

    async def test_same_id_separate_chats_and_cloud_wake_after_local_shutdown(self) -> None:
        await self.login()
        session = f"/sessions/{uuid4()}"
        path = session + "/turns/" + str(uuid4())
        for base, message in ((LOCAL, "本机聊天"), (CLOUD, "提交渲染")):
            response = await self.browser.put(base + path, json={"message": message, "create_session": True})
            self.assertEqual(response.status_code, 202, response.text)
            manager = (self.local if base == LOCAL else self.cloud).state.sessions
            await asyncio.gather(*manager._workers)
            self.assertEqual((await self.browser.get(base + session)).json()["turns"][0]["user"], message)
        self.assertEqual(len(self.job_ids), 1)
        self.assertEqual((await self.browser.get(LOCAL + "/tasks")).json(), [])
        task, = (await self.browser.get(CLOUD + "/tasks")).raise_for_status().json()
        self.assertEqual(task["id"], self.job_ids[0])
        self.assertNotIn("command", task)
        self.assertNotIn("result", task)
        await self.local_stack.aclose()
        self.done = True
        async with httpx.AsyncClient(base_url="http://cloud", transport=httpx.ASGITransport(app=self.cloud)) as direct:
            (await direct.post("/auth/login", json=CREDENTIALS)).raise_for_status()
            async with asyncio.timeout(15):
                while True:
                    detail = (await direct.get(session)).raise_for_status().json()
                    if len(detail["turns"]) == 2 and detail["turns"][-1]["status"] == "completed":
                        break
                    await asyncio.sleep(.1)
            await self.cloud.state.sessions.poll_jobs(self.cloud.state.agent, self.cloud.state.catalog)
            turns = (await direct.get(session)).json()["turns"]
            self.assertEqual([turn["task_update"] for turn in turns], [False, True])
            self.assertEqual(turns[1]["execution_environment"], "sandbox")
            self.assertEqual(len(self.job_ids), 1)
            self.assertEqual((await direct.get("/tasks")).json()[0]["state"], "completed")
            (await direct.post("/auth/register", json={**CREDENTIALS, "username": "other"})).raise_for_status()
            self.assertEqual((await direct.get("/tasks")).json(), [])
            self.assertEqual((await direct.get(LOCAL + "/sessions")).status_code, 404)

    async def test_cloud_unavailable_does_not_reroute(self) -> None:
        await self.login()

        def offline(req: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("offline")

        self.local.state.cloud_transport = httpx.MockTransport(offline)
        response = await self.browser.post(CLOUD + "/workspaces", json={"name": "未送达"})
        self.assertEqual(response.status_code, 503)
        self.assertEqual((await self.browser.get(LOCAL + "/workspaces")).json(), [])
        self.assertEqual((await self.browser.post(CLOUD + "/auth/logout")).status_code, 204)
        self.assertFalse(any(key.startswith("moegal_remote_") for key in self.browser.cookies))
        self.assertEqual((await self.browser.post(LOCAL + "/workspaces", json={"name": "仍可创建"})).status_code, 201)
