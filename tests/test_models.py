import asyncio
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import httpx
from openai import AsyncOpenAI
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.providers.deepseek import DeepSeekProvider

from moegal_factory.models.catalog import DEFAULT_MODEL
from moegal_factory.app import app


class ModelSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        db = Path(self.enterContext(TemporaryDirectory())) / "history.sqlite3"
        self.enterContext(patch.dict(os.environ, {"MOEGAL_DB_PATH": str(db)}))
        title_agent = Agent(FunctionModel(lambda messages, info: ModelResponse(parts=[TextPart("角色")])))
        self.enterContext(patch("moegal_factory.app.create_title_agent", return_value=title_agent))
        self.options = {"deepseek-v4-pro": "DeepSeek Pro", DEFAULT_MODEL: "DeepSeek Flash"}
        self.catalog_down = False
        self.removed_model = None
        self.chat_calls = []
        self.slow_started = asyncio.Event()
        self.resume = asyncio.Event()
        upstream = await self.enterAsyncContext(AsyncOpenAI(
            api_key="offline-test", base_url="https://deepseek.test", max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self.upstream)),
        ))
        provider = DeepSeekProvider(openai_client=upstream)
        self.enterContext(patch("moegal_factory.app.create_provider", return_value=provider))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        )

        (await self.client.post("/auth/register", json={"username": "tester", "password": "test-password"})).raise_for_status()

    async def upstream(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/models":
            if self.catalog_down:
                return httpx.Response(503, json={"error": {"message": "upstream details"}})
            return httpx.Response(200, json={"object": "list", "data": [
                {"id": id_, "name": name, "object": "model", "owned_by": "deepseek", "created": 0}
                for id_, name in self.options.items()
            ]})
        self.assertEqual(request.url.path, "/chat/completions")
        body = json.loads(request.content)
        model = body["model"]
        prompts = [m["content"] for m in body["messages"] if m["role"] == "user"]
        self.chat_calls.append((model, prompts))
        if model == self.removed_model:
            return httpx.Response(404, json={"error": {"message": "Model not found", "code": "model_not_found"}})
        if prompts[-1] == "慢一轮":
            self.slow_started.set()
            await self.resume.wait()
        return httpx.Response(200, json={
            "id": "answer", "object": "chat.completion", "created": 1, "model": model,
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": " / ".join(prompts),
            }}],
        })

    async def test_live_catalog_refresh_and_defaults(self):
        catalog = (await self.client.get("/models")).json()
        self.assertEqual(catalog["default_model"], DEFAULT_MODEL)
        self.assertEqual(catalog["models"], [{"id": k, "name": v} for k, v in self.options.items()])
        self.options = {"new-model": None}
        self.assertEqual((await self.client.get("/models")).json(), {
            "default_model": "new-model", "models": [{"id": "new-model", "name": "new-model"}],
        })
        self.options = {}
        self.assertEqual((await self.client.get("/models")).json(), {"default_model": None, "models": []})

    async def test_legacy_chat_works_during_catalog_failure(self):
        self.catalog_down = True
        result = await self.client.get("/models")
        self.assertEqual(result.status_code, 502)
        self.assertNotIn("upstream details", result.text)
        reply = await self.client.post("/chat", json={"message": "你好"})
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(set(reply.json()), {"session_id", "reply"})
        self.assertEqual(self.chat_calls, [(DEFAULT_MODEL, ["你好"])])
        self.removed_model = DEFAULT_MODEL
        default_failure = await self.client.post("/chat", json={"message": "再试一次"})
        self.assertEqual(default_failure.status_code, 502)

    async def test_reselect_after_withdrawn_model_keeps_history(self):
        first = await self.client.post("/chat", json={"message": "小夏", "model": DEFAULT_MODEL})
        sid = first.json()["session_id"]
        turn = {"message": "叫什么", "model": "deepseek-v4-pro", "session_id": sid}
        # The provider withdraws the model after it was listed.
        self.removed_model = turn["model"]
        failed = await self.client.post("/chat", json=turn)
        self.assertEqual(failed.status_code, 422)
        self.assertEqual(failed.json()["detail"]["code"], "model_unavailable")
        del self.options[turn["model"]]
        await self.client.get("/models")
        self.chat_calls.clear()
        self.assertEqual((await self.client.post("/chat", json=turn)).status_code, 422)
        self.assertEqual(self.chat_calls, [])
        turn["model"] = DEFAULT_MODEL
        retry = await self.client.post("/chat", json=turn)
        self.assertEqual(retry.json(), {"session_id": sid, "reply": "小夏 / 叫什么"})

    async def test_model_and_history_are_scoped_to_each_request(self):
        first = await self.client.post("/chat", json={"message": "小夏", "model": DEFAULT_MODEL})
        sid = first.json()["session_id"]
        async with asyncio.TaskGroup() as group:
            slow = group.create_task(self.client.post("/chat", json={
                "message": "慢一轮", "model": "deepseek-v4-pro", "session_id": sid,
            }))
            try:
                async with asyncio.timeout(5):
                    await self.slow_started.wait()
                    other = await self.client.post("/chat", json={"message": "小冬", "model": DEFAULT_MODEL})
                    self.assertNotEqual(other.json()["session_id"], sid)
                    self.assertEqual(other.json()["reply"], "小冬")
            finally:
                self.resume.set()
        self.assertEqual(slow.result().json(), {"session_id": sid, "reply": "小夏 / 慢一轮"})
        self.options["deepseek-v4-pro"] = "renamed provider model"
        await self.client.get("/models")
        turns = (await self.client.get(f"/sessions/{sid}")).json()["turns"]
        self.assertEqual([turn["model"]["name"] for turn in turns], ["DeepSeek Flash", "DeepSeek Pro"])
        self.assertEqual([turn["user"] for turn in turns], ["小夏", "慢一轮"])
        self.assertEqual(self.chat_calls, [
            (DEFAULT_MODEL, ["小夏"]), ("deepseek-v4-pro", ["小夏", "慢一轮"]), (DEFAULT_MODEL, ["小冬"]),
        ])

    async def test_withdrawn_stream_model_can_be_followed_by_a_legacy_reply(self):
        self.removed_model = "deepseek-v4-pro"
        sid = str(uuid4())
        url = f"/sessions/{sid}/turns/{uuid4()}"
        body = {"message": "设计一个角色", "model": self.removed_model, "create_session": True}
        self.assertEqual((await self.client.put(url, json=body)).status_code, 202)
        await self.client.get(f"/sessions/{sid}/events")
        failed, = (await self.client.put(url, json=body)).json()["turns"]
        self.assertEqual((failed["status"], failed["error"]), ("failed", "model_unavailable"))
        self.assertEqual(len(self.chat_calls), 1)
        reply = await self.client.post("/chat", json={"session_id": sid, "message": "换个思路"})
        self.assertEqual(reply.json(), {"session_id": sid, "reply": "换个思路"})
        await self.client.get(f"/sessions/{sid}/events")
        detail = (await self.client.get(f"/sessions/{sid}")).json()
        self.assertEqual(detail["title"], "角色")
        self.assertEqual([turn["status"] for turn in detail["turns"]], ["failed", "completed"])
