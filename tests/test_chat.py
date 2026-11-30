import asyncio
import os
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from moegal_factory.agent import create_agent
from moegal_factory.app import app


class AgentConfigTests(unittest.TestCase):
    def test_missing_key(self):
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}):
            with self.assertRaisesRegex(RuntimeError, "DEEPSEEK_API_KEY"):
                create_agent()


class ChatTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.model_unavailable = False
        self.slow_turn_started = asyncio.Event()
        self.resume_turn = asyncio.Event()
        model = FunctionModel(self.reply_with_history)
        self.enterContext(patch("moegal_factory.app.create_provider"))
        self.enterContext(patch("moegal_factory.app.create_agent", return_value=Agent(model)))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        )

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
