import asyncio
import asyncpg
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
from pydantic import ValidationError
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ThinkingPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from moegal_factory.harness.agent import create_provider
from moegal_factory.config import Model, Upstream
from tests.services import test_services
from moegal_factory.app import app


class AgentConfigTests(unittest.TestCase):
    def test_missing_key(self):
        with self.assertRaisesRegex(RuntimeError, "api_key"):
            create_provider("Gateway", Upstream())

    def test_explicit_upstream_configuration_and_secret_redaction(self):
        with self.assertRaises(ValidationError) as error:
            Model(default_model="Gateway::test-model", Gateway={"api_key": "private-key"})
        self.assertIn("base_url", str(error.exception))
        self.assertNotIn("private-key", str(error.exception))
        for url in ("ftp://example.test", "https://user:password@example.test/v1",
                    "https://example.test/v1/chat/completions", "https://example.test/v1/models",
                    "https://example.test/v1/responses/",
                    "https://example.test/v1?key=value", "https://example.test/a b"):
            with self.subTest(url=url), self.assertRaises(ValidationError):
                Model(default_model="Gateway::test-model", Gateway={"api_key": "mock", "base_url": url})
        with self.assertRaises(ValidationError):
            Model(models=[{"id": "same"}, {"id": "same"}])
        with self.assertRaises(ValidationError):
            Model(default_model="test-model", provider="openai-compatible", api_key="mock", base_url="https://example.test/v1")
        settings = Model(default_model=" Gateway::test-model ", Gateway={
            "api_key": "mock", "base_url": "https://example.test/v1/",
        })
        self.assertEqual((settings.providers["Gateway"].base_url, settings.default_model),
                         ("https://example.test/v1", "gateway::test-model"))

    def test_multiple_provider_configuration(self):
        extra = {"base_url": "https://openai.test/v1", "api_key": "test"}
        with self.assertRaises(ValidationError):
            Model(OpenAI=extra, openai=extra, default_model="openai::model")
        with self.assertRaises(ValidationError):
            Model(OpenAI=extra, default_model="model")
        with self.assertRaises(ValidationError):
            Model(providers=[extra], default_model="openai::model")
        model = Model(OpenAI=extra, default_model="OpenAI::model")
        self.assertEqual(model.default_model, "openai::model")
        self.assertTrue(model.providers["OpenAI"].enabled)
        model = Model(OpenAI={**extra, "api_key": ""})
        self.assertFalse(model.providers["OpenAI"].enabled)


class RestartTests(unittest.IsolatedAsyncioTestCase):
    async def test_reopen_database_with_a_fresh_lifespan(self):
        await self.enterAsyncContext(test_services())
        self.enterContext(patch("moegal_factory.app.create_provider"))

        def respond(messages, _info):
            prompts = [p.content for m in messages for p in m.parts if isinstance(p, UserPromptPart) and isinstance(p.content, str)]
            return ModelResponse(parts=[ThinkingPart("回顾提问。", signature="private signature", provider_name="function"),
                                        ThinkingPart("核对名字。"), TextPart(" / ".join(prompts))])

        async def unfinished_title(_messages, _info):
            await asyncio.Event().wait()

        self.enterContext(patch("moegal_factory.app.create_agent", side_effect=lambda _: Agent(FunctionModel(respond))))
        self.enterContext(patch("moegal_factory.app.create_title_agent",
                                side_effect=lambda _: Agent(FunctionModel(unfinished_title))))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            async with app.router.lifespan_context(app):
                (await client.post("/auth/register", json={"username": "tester", "password": "test-password"})).raise_for_status()
                sid = (await client.post("/chat", json={"message": "小夏"})).json()["session_id"]
            self.assertTrue(sid)
            async with app.router.lifespan_context(app):
                summary, = (await client.get("/sessions")).json()["sessions"]
                self.assertEqual((summary["title"], summary["title_pending"]), ("小夏", False))
                reply = await client.post("/chat", json={"session_id": sid, "message": "叫什么"})
                self.assertEqual(reply.json(), {"session_id": sid, "reply": "小夏 / 叫什么"})
                detail = await client.get(f"/sessions/{sid}")
                self.assertEqual([turn["user"] for turn in detail.json()["turns"]], ["小夏", "叫什么"])
                self.assertEqual([turn["thinking"] for turn in detail.json()["turns"]], ["回顾提问。\n\n核对名字。"] * 2)
                self.assertNotIn("private signature", detail.text)


class ChatTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await self.enterAsyncContext(test_services())
        self.model_unavailable = False
        self.slow_turn_started = asyncio.Event()
        self.resume_turn = asyncio.Event()
        self.title_started = asyncio.Event()
        self.finish_title = asyncio.Event()
        self.finish_title.set()
        self.title_fails = False
        self.title_calls = 0
        model = FunctionModel(self.reply_with_history)
        self.enterContext(patch("moegal_factory.app.create_provider"))
        self.enterContext(patch("moegal_factory.app.create_agent", return_value=Agent(model)))
        self.enterContext(patch("moegal_factory.app.create_title_agent", return_value=Agent(FunctionModel(self.title))))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        )

        self.owner = (await self.client.post("/auth/register", json={"username": "tester", "password": "test-password"})).json()["id"]

    async def title(self, _messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        self.title_calls += 1
        self.title_started.set()
        await self.finish_title.wait()
        if self.title_fails:
            raise ModelHTTPError(status_code=503, model_name="offline", body="offline")
        return ModelResponse(parts=[TextPart("角色名字")])

    async def settled_history(self):
        async with asyncio.timeout(5):
            while True:
                records = (await self.client.get("/sessions")).json()["sessions"]
                if all(not item["title_pending"] for item in records):
                    return records
                await asyncio.sleep(.01)

    async def reply_with_history(
        self, messages: list[ModelMessage], _info: AgentInfo
    ) -> ModelResponse:
        if self.model_unavailable:
            raise ModelHTTPError(status_code=503, model_name="offline", body="test upstream error")
        prompts = [
            part.content
            for message in messages
            for part in message.parts
            if isinstance(part, UserPromptPart) and isinstance(part.content, str)
        ]
        if prompts[-1] == "慢请求":
            self.slow_turn_started.set()
            await self.resume_turn.wait()
        return ModelResponse(parts=[TextPart(" / ".join(prompts))])

    async def send(self, message: str, session_id: str | None = None) -> httpx.Response:
        body = {"message": message}
        if session_id is not None:
            body["session_id"] = session_id
        return await self.client.post("/chat", json=body)

    async def test_rename_session_validation_ownership_and_activity(self) -> None:
        project = (await self.client.post("/workspaces", json={"name": "项目"})).json()["id"]
        chat = await self.client.post("/chat", json={"message": "第一问", "workspace_id": project})
        key = chat.raise_for_status().json()["session_id"]
        await self.send("第二问")
        before = await self.settled_history()
        path = f"/sessions/{key}"
        for title in ("  ", "夏" * 81, "a\nb", "a\x00b", None):
            self.assertEqual((await self.client.patch(path, json={"title": title})).status_code, 422)
        for row in before:
            result = await self.client.patch("/sessions/" + row["session_id"], json={"title": "  同名  "})
            self.assertEqual(result.raise_for_status().json(), {**row, "title": "同名"})
        self.assertEqual(await self.settled_history(), [{**row, "title": "同名"} for row in before])
        detail = (await self.client.get(path)).json()
        self.assertEqual((detail["title"], detail["workspace_id"], detail["turns"][0]["user"]), ("同名", project, "第一问"))
        self.assertEqual((await self.client.patch(f"/sessions/{uuid4()}", json={"title": "无效"})).status_code, 404)
        self.client.cookies.clear()
        self.assertEqual((await self.client.patch(path, json={"title": "无效"})).status_code, 401)
        (await self.client.post("/auth/register", json={"username": "other", "password": "test-password"})).raise_for_status()
        self.assertEqual((await self.client.patch(path, json={"title": "无效"})).status_code, 404)

    async def test_history_and_isolation(self):
        first = await self.send("小夏")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.headers["content-type"], "application/json; charset=utf-8")
        session_id = first.json()["session_id"]
        self.assertEqual(str(UUID(session_id)), session_id)

        other = await self.send("小冬")
        self.assertNotEqual(other.json()["session_id"], session_id)
        self.assertEqual(other.json()["reply"], "小冬")

        follow_up = await self.send("角色叫什么", session_id)
        self.assertEqual(follow_up.json(), {"session_id": session_id, "reply": "小夏 / 角色叫什么"})

    async def test_invalid_input_and_unknown_session(self):
        for blank in ("", "  \n  "):
            with self.subTest(message=blank):
                self.assertEqual((await self.send(blank)).status_code, 422)
        self.assertEqual((await self.send("你好", str(uuid4()))).status_code, 404)
        self.assertEqual((await self.client.get(f"/sessions/{uuid4()}")).status_code, 404)
        self.assertEqual((await self.client.get("/sessions")).json(), {"sessions": []})

    async def test_first_turn_and_fallback_title_are_saved_before_titling_finishes(self):
        self.finish_title.clear()
        first = await self.send("我的角色叫小夏")
        sid = first.json()["session_id"]
        await asyncio.wait_for(self.title_started.wait(), 5)
        summary, = (await self.client.get("/sessions")).json()["sessions"]
        self.assertEqual((summary["title"], summary["title_pending"]), ("我的角色叫小夏", True))
        await self.send("继续", sid)
        self.finish_title.set()
        updated, = await self.settled_history()
        self.assertEqual(updated["title"], "角色名字")
        self.assertEqual(self.title_calls, 1)
        detail = (await self.client.get(f"/sessions/{sid}")).json()
        self.assertEqual([x["assistant"] for x in detail["turns"]], ["我的角色叫小夏", "我的角色叫小夏 / 继续"])
        self.assertEqual(len({x["id"] for x in detail["turns"]}), 2)

    async def test_title_failure_keeps_first_question_and_failed_chat_writes_nothing(self):
        self.model_unavailable = True
        self.assertEqual((await self.send("失败")).status_code, 502)
        self.assertEqual(await self.settled_history(), [])
        self.model_unavailable = False
        self.title_fails = True
        await self.send("一段  很长的\n提问")
        record, = await self.settled_history()
        self.assertEqual(record["title"], "一段 很长的 提问")

    async def test_history_order_tracks_successful_turns_only(self):
        self.finish_title.clear()
        first = (await self.send("第一段")).json()["session_id"]
        second = (await self.send("第二段")).json()["session_id"]
        before = (await self.client.get("/sessions")).json()["sessions"]
        self.assertEqual([s["session_id"] for s in before], [second, first])
        self.finish_title.set()
        self.model_unavailable = True
        self.assertEqual((await self.send("失败的后续", first)).status_code, 502)
        after = await self.settled_history()
        self.assertEqual([(s["session_id"], s["updated_at"]) for s in after],
                         [(s["session_id"], s["updated_at"]) for s in before])
        self.model_unavailable = False
        await self.send("继续第一段", first)
        self.assertEqual([s["session_id"] for s in await self.settled_history()], [first, second])

    async def test_failed_database_write_can_be_retried_without_a_partial_turn(self):
        with patch.object(app.state.sessions.store, "write_record", side_effect=asyncpg.PostgresError("disk full")):
            response = await self.send("第一条")
            self.assertEqual(response.status_code, 503)
            self.assertEqual(await self.settled_history(), [])
            self.assertEqual(self.title_calls, 0)
        sid = (await self.send("第一条")).json()["session_id"]
        with patch.object(app.state.sessions.store, "write_record", side_effect=asyncpg.PostgresError("disk full")):
            self.assertEqual((await self.send("第二条", sid)).status_code, 503)
        turns = (await self.client.get(f"/sessions/{sid}")).json()["turns"]
        self.assertEqual([t["user"] for t in turns], ["第一条"])
        self.assertEqual((await self.send("第二条", sid)).json()["reply"], "第一条 / 第二条")

    async def test_failed_delete_rolls_back_and_leaves_other_conversations_intact(self):
        target = (await self.send("要删除的对话")).json()["session_id"]
        other = (await self.send("保留的对话")).json()["session_id"]
        await self.settled_history()
        with patch("pydantic_ai_harness.conversation_store.PostgresConversationStore.delete_record",
                   side_effect=asyncpg.PostgresError("disk full")):
            self.assertEqual((await self.client.delete(f"/sessions/{target}")).status_code, 503)
        self.assertFalse(await app.state.sessions.store.was_deleted(target, self.owner))
        self.assertEqual((await self.send("继续", target)).json()["reply"], "要删除的对话 / 继续")
        store = app.state.sessions.store
        record = await store.read_record(target)
        entries = await store.read_history(record.head_id)
        self.assertTrue(entries)
        self.assertEqual((await self.client.delete(f"/sessions/{target}")).status_code, 204)
        for entry in entries:
            with self.assertRaises(KeyError):
                await store.read_entry(entry.id)
        self.assertEqual((await self.client.get(f"/sessions/{target}")).status_code, 404)
        self.assertEqual((await self.send("继续", other)).json()["reply"], "保留的对话 / 继续")
        self.assertEqual([s["session_id"] for s in await self.settled_history()], [other])

    async def test_delete_cancels_non_streaming_reply(self):
        sid = (await self.send("第一条")).json()["session_id"]
        slow = asyncio.create_task(self.send("慢请求", sid))
        try:
            await asyncio.wait_for(self.slow_turn_started.wait(), 5)
            self.assertEqual((await self.client.delete(f"/sessions/{sid}")).status_code, 204)
            self.assertEqual((await asyncio.wait_for(slow, 5)).status_code, 410)
        finally:
            self.resume_turn.set()

    async def test_failed_turn_can_be_retried(self):
        session_id = (await self.send("第一条")).json()["session_id"]
        self.model_unavailable = True
        failure = await self.send("第二条", session_id)
        self.assertEqual(failure.status_code, 502)
        self.assertNotIn("test upstream error", failure.text)

        self.model_unavailable = False
        retry = await self.send("第二条", session_id)
        self.assertEqual(retry.json()["reply"], "第一条 / 第二条")

    async def test_concurrent_turns(self):
        session_id = (await self.send("开始")).json()["session_id"]
        async with asyncio.TaskGroup() as tasks:
            slow = tasks.create_task(self.send("慢请求", session_id))
            try:
                async with asyncio.timeout(5):
                    await self.slow_turn_started.wait()
                    queued = tasks.create_task(self.send("下一条", session_id))
                    other = await self.send("独立会话")
                    self.assertEqual(other.json()["reply"], "独立会话")
            finally:
                self.resume_turn.set()
        self.assertEqual(slow.result().json()["reply"], "开始 / 慢请求")
        self.assertEqual(queued.result().json()["reply"], "开始 / 慢请求 / 下一条")
