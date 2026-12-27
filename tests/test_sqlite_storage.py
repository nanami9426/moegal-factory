"""本机库的调度权、原子提交、并发和异常退出验证。全程不使用 WSL 或模型服务。"""

import asyncio
import json
import os
import sqlite3
import sys
import threading
import unittest
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
from pydantic import ValidationError
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

from moegal_factory.app import create_app
from moegal_factory.auth.routes import LOCAL_COOKIE
from moegal_factory.chat.jobs import wake_id
from moegal_factory.chat.store import ChatStore
from moegal_factory.chat.task_search import search_tasks
from moegal_factory.config import Settings
from moegal_factory.profiles import ROOT, local_database_path
from moegal_factory.runtime.powershell import get_shell_path
from moegal_factory.storage.sessions import save_effect
from moegal_factory.storage.sqlite import SQLitePool, sqlite_pool
from tests.services import TEST_MODEL_ID, sign_in, test_services

ORIGIN = "http://127.0.0.1:5000"


class SQLiteFile(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.folder / "用户目录" / "moegal.db"

    def test_standalone_configuration(self) -> None:
        with patch.dict(os.environ, LOCALAPPDATA=str(self.folder), XDG_DATA_HOME=str(self.folder)):
            self.assertEqual(local_database_path(), self.folder / "MoegalFactory/database/moegal.db")
        self.assertEqual(local_database_path("data/dev.db"), ROOT / "data/dev.db")
        local = Settings.load(path=ROOT / "harness.example.toml")
        self.assertEqual(local.runtime.mode, "local")
        self.assertFalse(local.database.dsn.get_secret_value())
        self.assertFalse(local.runtime.cloud_url)
        for mode, database in (
            ("local", {"dsn": "postgresql://localhost/unused"}),
            ("local", {"path": "postgresql://localhost/unused"}),
            ("cloud", {"path": "unused.db"}),
            ("cloud", {}),
        ):
            with self.subTest(mode=mode, database=database), self.assertRaises(ValidationError):
                Settings(runtime={"mode": mode}, database=database)

    async def test_foreign_database_is_unchanged(self) -> None:
        self.path.parent.mkdir()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE unrelated (name TEXT)")
        before = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, "本机数据库"):
            async with sqlite_pool(self.path):
                self.fail()
        self.assertEqual(self.path.read_bytes(), before)

    async def test_process_exit_recovers_wal_and_releases_dispatcher(self) -> None:
        # 不调用连接清理代码，模拟正在提交下一批数据时进程意外退出。
        script = """
import asyncio, os, sys
from pathlib import Path
from moegal_factory.storage.sqlite import sqlite_pool
async def main():
    async with sqlite_pool(Path(sys.argv[1])) as pool:
        await pool.execute("INSERT INTO moegal_deleted_sessions VALUES('saved','owner')")
        async with pool.acquire() as db, db.transaction():
            await db.execute("INSERT INTO moegal_deleted_sessions VALUES('uncommitted','owner')")
            os._exit(37)
asyncio.run(main())
"""
        child = await asyncio.create_subprocess_exec(sys.executable, "-c", script, str(self.path), cwd=ROOT)
        self.assertEqual(await asyncio.wait_for(child.wait(), 25), 37)
        async with sqlite_pool(self.path) as pool:
            self.assertEqual(await pool.fetchval("PRAGMA integrity_check"), "ok")
            self.assertEqual(await pool.fetch("PRAGMA foreign_key_check"), [])
            self.assertEqual(await pool.fetchval("PRAGMA journal_mode"), "wal")
            self.assertEqual(await pool.fetch("SELECT session_id FROM moegal_deleted_sessions"), [{"session_id": "saved"}])

    async def test_cancellation_finishes_worker_before_rollback_and_reuse(self) -> None:
        started, proceed = threading.Event(), threading.Event()
        async with sqlite_pool(self.path) as pool:
            async def interrupted() -> None:
                async with pool.acquire() as db, db.transaction():
                    await db.execute("INSERT INTO moegal_deleted_sessions VALUES('pending','owner')")
                    await db.run(started.set)
                    await db.run(proceed.wait, 5)

            task = asyncio.create_task(interrupted())
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 5))
                # 同时读取只能看到提交过的数据，不能看到尚在处理中间的记录。
                self.assertEqual(await pool.fetchval("SELECT count(*) FROM moegal_deleted_sessions"), 0)
                task.cancel()
            finally:
                proceed.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            async with pool.acquire() as db, db.transaction():
                await db.execute("INSERT INTO moegal_deleted_sessions VALUES('fresh','owner')")
                with self.assertRaisesRegex(ValueError, "abort"):
                    async with db.transaction():
                        await db.execute("INSERT INTO moegal_deleted_sessions VALUES('inner','owner')")
                        raise ValueError("abort")
            self.assertEqual(await pool.fetch("SELECT session_id FROM moegal_deleted_sessions"), [{"session_id": "fresh"}])


class SQLiteWorkflows(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.settings = await self.enterAsyncContext(test_services(local=True))
        self.enterContext(patch("moegal_factory.app.create_provider"))
        self.enterContext(patch("moegal_factory.app.monitor_jobs", return_value=None))
        self.enterContext(patch(
            "moegal_factory.app.create_agent",
            side_effect=lambda _: Agent(FunctionModel(self.answer, stream_function=self.stream)),
        ))
        self.enterContext(patch(
            "moegal_factory.app.create_title_agent",
            side_effect=lambda _: Agent(FunctionModel(self.answer)),
        ))
        self.stack = await self.enterAsyncContext(AsyncExitStack())
        self.app = create_app(self.settings)
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url=ORIGIN,
        ))
        await self.start()
        self.owner = await sign_in(self.client, True)

    async def start(self) -> None:
        await self.stack.enter_async_context(self.app.router.lifespan_context(self.app))
        self.sessions = self.app.state.sessions
        self.pool = self.sessions.jobs.pool
        self.assertIsInstance(self.pool, SQLitePool)

    @staticmethod
    def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart("已完成")])

    @staticmethod
    async def stream(
        messages: list[ModelMessage], info: AgentInfo,
    ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
        part = messages[-1].parts[-1]
        if isinstance(part, UserPromptPart) and part.content == "后台":
            call = ToolCallPart("submit_command", {"command": "Write-Output 'sqlite-ok'", "description": "验证本机"})
            yield {0: DeltaToolCall(name=call.tool_name, json_args=call.args_as_json_str(), tool_call_id=call.tool_call_id)}
        else:
            yield "本机回复"

    async def completed(self, key: str, count: int = 1) -> dict:
        async with asyncio.timeout(25):
            while True:
                detail = (await self.client.get("/sessions/" + key)).raise_for_status().json()
                if len(detail["turns"]) >= count and detail["turns"][-1]["status"] != "streaming":
                    self.assertEqual(detail["turns"][-1]["status"], "completed", detail["turns"][-1])
                    return detail
                await asyncio.sleep(.03)

    async def test_many_sessions_and_profile_survive_restart(self) -> None:
        hidden = ["hidden", "模型"]
        user = await self.app.state.auth.resolve(self.client.cookies[LOCAL_COOKIE])
        self.assertIsNotNone(user)
        await self.app.state.auth.set_hidden_models(user, hidden)
        await self.app.state.auth.set_model_effort(user, TEST_MODEL_ID, "high")
        await self.app.state.auth.set_avatar(user, b"local-test")
        project = (await self.client.post("/workspaces", json={"name": "并发"})).raise_for_status().json()["id"]

        async def submit(index: int) -> str:
            key, turn = str(uuid4()), str(uuid4())
            path = f"/sessions/{key}/turns/{turn}"
            body = {"create_session": True, "message": f"问题 {index}", "workspace_id": project}
            (await self.client.put(path, json=body)).raise_for_status()
            (await self.client.put(path, json=body)).raise_for_status()
            detail = await self.completed(key)
            self.assertEqual(len(detail["turns"]), 1)
            self.assertEqual(detail["turns"][0]["user"], body["message"])
            return key

        keys = await asyncio.gather(*(submit(i) for i in range(8)))
        await self.stack.aclose()
        await self.start()
        self.client.cookies.clear()
        self.assertEqual(await sign_in(self.client, True), self.owner)
        account = (await self.client.get("/auth/me")).raise_for_status().json()
        self.assertEqual(account["hidden_model_ids"], hidden)
        self.assertEqual(account["model_efforts"][TEST_MODEL_ID], "high")
        self.assertEqual((await self.client.get("/auth/avatar")).content, b"local-test")
        self.assertEqual({r["session_id"] for r in (await self.client.get("/sessions")).json()["sessions"]}, set(keys))
        self.assertEqual(await self.pool.fetchval("SELECT count(*) FROM moegal_run_checkpoints"), 0)
        (await self.client.delete("/workspaces/" + project)).raise_for_status()
        self.assertEqual((await self.client.get("/sessions")).json()["sessions"], [])
        self.assertEqual(await self.pool.fetch("PRAGMA foreign_key_check"), [])

    async def test_rejected_message_rolls_back_upload_and_retries_same_ids(self) -> None:
        ref = (await self.client.post("/uploads/drafts?name=asset.glb&size=4", content=b"glTF")).raise_for_status().json()
        key, turn = str(uuid4()), str(uuid4())
        path = f"/sessions/{key}/turns/{turn}"
        body = {"create_session": True, "message": "接纳", "attachment_ids": [ref["id"]]}
        # 故障注入点在 SDK 的写入保存点之后，业务事务提交之前。
        with patch.object(ChatStore, "_deliver", side_effect=sqlite3.OperationalError("injected")):
            rejected = await self.client.put(path, json=body)
            self.assertEqual(rejected.status_code, 503)
        self.assertIsNone(await self.sessions.store.read_record(key))
        self.assertEqual(await self.pool.fetchrow("SELECT state,scope FROM moegal_uploads WHERE id=$1", ref["id"]),
                         {"state": "draft", "scope": None})
        self.assertEqual(await self.pool.fetchval("SELECT count(*) FROM moegal_session_upload_dirs"), 0)
        (await self.client.put(path, json=body)).raise_for_status()
        await self.completed(key)
        resource = f"/sessions/{key}/uploads/{ref['id']}"
        self.assertEqual((await self.client.get(resource)).raise_for_status().content, b"glTF")
        await self.stack.aclose()
        await self.start()
        self.assertEqual((await self.client.get(resource)).raise_for_status().content, b"glTF")
        (await self.client.delete("/sessions/" + key)).raise_for_status()
        self.assertEqual((await self.client.put(path, json=body)).status_code, 410)

    @unittest.skipUnless(get_shell_path(), "需要 Windows PowerShell 执行本机任务")
    async def test_real_command_and_terminal_notification_once_after_restart(self) -> None:
        key, tid = str(uuid4()), str(uuid4())
        submitted = await self.client.put(f"/sessions/{key}/turns/{tid}", json={"message": "后台", "create_session": True})
        submitted.raise_for_status()
        task, = (await self.completed(key))["turns"][0]["tasks"]
        async with asyncio.timeout(20):
            while (row := await self.sessions.jobs.sync(task["id"]))["state"] != "completed":
                self.assertNotIn(row["state"], ["failed", "interrupted", "cancelled", "timed_out"])
                await asyncio.sleep(.05)
        self.assertIn("sqlite-ok", json.loads(row["snapshot"])["result"]["stdout"])
        await self.stack.aclose()
        await self.start()
        await self.sessions.poll_jobs(self.app.state.agent, self.app.state.catalog)
        turns = (await self.completed(key, 2))["turns"]
        self.assertEqual(turns[1]["id"], wake_id(task["id"]))
        self.assertTrue(turns[1]["task_update"])
        self.assertEqual((await self.client.get("/tasks")).json()[0]["state"], "completed")
        await self.stack.aclose()
        await self.start()
        await self.sessions.poll_jobs(self.app.state.agent, self.app.state.catalog)
        self.assertEqual(len((await self.completed(key, 2))["turns"]), 2)
        self.assertEqual(await self.pool.fetchval("SELECT delivered FROM moegal_jobs WHERE id=$1", task["id"]), 2)

    async def test_paginated_task_search_and_effect_receipts(self) -> None:
        key, turn = str(uuid4()), str(uuid4())
        response = await self.client.put(f"/sessions/{key}/turns/{turn}", json={"create_session": True, "message": "测试"})
        response.raise_for_status()
        await self.completed(key)
        now = datetime.now(UTC)
        ids = [str(uuid4()) for _ in range(9)]
        await self.pool.executemany("""
            INSERT INTO moegal_jobs(id,owner,session_id,turn_id,created,model,description,command,prompt,
                                    state,backend,kind,execution_environment,delivered)
            VALUES($1,$2,$3,$4,$5,$6,$7,'RENDER X_%','场景','completed','native','windows.shell','windows',2)
        """, [(job, self.owner, key, turn, now + timedelta(seconds=i), TEST_MODEL_ID, "场景" if i < 6 else "预览")
              for i, job in enumerate(ids)])
        result = await search_tasks(self.pool, self.owner, key, ZoneInfo("Asia/Shanghai"),
                                    keywords=["场景", "render", "x_%"], created_from=now, created_before=now+timedelta(seconds=8))
        next_page = await search_tasks(self.pool, self.owner, key, ZoneInfo("UTC"), cursor=result["next_cursor"])
        self.assertEqual([r["id"] for r in result["items"] + next_page["items"]], ids[5::-1] + ids[7:5:-1])
        self.assertIsNone(next_page["next_cursor"])
        call = 'x.y"$[]'
        async with self.pool.acquire() as db, db.transaction():
            await db.execute("INSERT INTO moegal_run_checkpoints(session_id,turn_id,attempt) VALUES ($1,$2,1)", key, turn)
            await save_effect(db, key, turn, 1, call, {"status": "started", "return": None})
            await save_effect(db, key, turn, 1, call, {"return": "result"})
        effects = json.loads(await self.pool.fetchval("SELECT effects FROM moegal_run_checkpoints WHERE session_id=$1", key))
        self.assertEqual(effects[call], {"status": "started", "return": "result"})
