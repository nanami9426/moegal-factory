import asyncio
import json
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
import httpx2
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from moegal_factory.app import app
from moegal_factory.models.capabilities import effort_options
from tests.services import TEST_MODEL_ID, TEST_UPSTREAM_MODEL_ID, test_services


class EffortTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.calls: list[dict] = []
        self.block = asyncio.Event()
        self.release = asyncio.Event()
        self.credentials = {"username": "tester", "password": "test-password"}
        await self.enterAsyncContext(test_services())
        self.enterContext(patch("moegal_factory.app.create_async_httpx2_client", side_effect=lambda:
                                httpx2.AsyncClient(transport=httpx2.MockTransport(self.upstream))))
        self.enterContext(patch("moegal_factory.app.create_title_agent", return_value=Agent(FunctionModel(
            lambda messages, info: ModelResponse(parts=[TextPart("测试")])))))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"))
        (await self.client.post("/auth/register", json=self.credentials)).raise_for_status()

    async def upstream(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/models"):
            return httpx2.Response(200, json={"object": "list", "data": [
                {"id": name, "object": "model", "owned_by": "test", "created": 1,
                 "effort": {"supported_levels": ["low", "high", "max"], "default_level": "high"}}
                for name in (TEST_UPSTREAM_MODEL_ID, "deepseek-v4-pro")
            ]})
        data = json.loads(request.content)
        self.calls.append(data)
        reply = {"id": "a", "model": data["model"], "created": 1}
        if data.get("stream"):
            if not self.block.is_set():
                self.block.set()
                await self.release.wait()
            chunk = {**reply, "object": "chat.completion.chunk", "choices": [
                {"index": 0, "delta": {"content": "OK"}, "finish_reason": "stop"}]}
            return httpx2.Response(200, headers={"Content-Type": "text/event-stream"},
                                   content=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")
        return httpx2.Response(200, json={**reply, "object": "chat.completion", "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}]})

    async def test_deepseek_wire_and_default_isolation(self) -> None:
        models = (await self.client.get("/models")).json()["models"]
        self.assertEqual(models[0]["effort"], {
            "supported_levels": ["low", "high", "max"], "can_disable": True, "default_level": "high",
        })
        for effort in ("none", "max", "low", None):
            result = await self.client.post("/chat", json={"message": "你好", "reasoning_effort": effort})
            result.raise_for_status()
            data = self.calls[-1]
            if effort is None:
                self.assertNotIn("thinking", data)
                self.assertNotIn("reasoning_effort", data)
            elif effort == "none":
                self.assertEqual(data["thinking"], {"type": "disabled"})
                self.assertNotIn("reasoning_effort", data)
            else:
                self.assertEqual(data["thinking"], {"type": "enabled"})
                self.assertEqual(data["reasoning_effort"], effort)
            detail = (await self.client.get("/sessions/" + result.json()["session_id"])).json()
            self.assertEqual(detail["turns"][0]["model"].get("reasoning_effort"), effort)
        self.assertEqual((await self.client.get("/models")).json()["models"], models)

    async def test_preferences_per_account_and_model(self) -> None:
        path = "/auth/model-effort"
        first = {"model": TEST_MODEL_ID, "reasoning_effort": "none"}
        second = {"model": "deepseek::deepseek-v4-pro", "reasoning_effort": "max"}
        for body in (first, second):
            self.assertEqual((await self.client.put(path, json=body)).raise_for_status().json(), body)
        for invalid in ("medium", "other"):
            self.assertEqual((await self.client.put(path, json={**first, "reasoning_effort": invalid})).status_code, 422)
        expected = {TEST_MODEL_ID: "none", second["model"]: "max"}
        account = (await self.client.put("/auth/model-visibility", json={"hidden_model_ids": []})).json()
        self.assertEqual(account["model_efforts"], expected)
        other = await self.client.post("/auth/register", json={**self.credentials, "username": "another"})
        self.assertEqual(other.json()["model_efforts"], {})
        await self.client.post("/auth/logout")
        self.assertEqual((await self.client.put(path, json=first)).status_code, 401)
        self.assertEqual((await self.client.post("/auth/login", json=self.credentials)).json()["model_efforts"], expected)
        (await self.client.put(path, json={**first, "reasoning_effort": None})).raise_for_status()
        self.assertEqual((await self.client.get("/auth/me")).json()["model_efforts"], {second["model"]: "max"})

    async def test_queue_replay_and_idempotency(self) -> None:
        path = "/sessions/" + str(uuid4())
        first, queued = (path + "/turns/" + str(uuid4()) for _ in range(2))
        body = {"message": "第一条", "create_session": True, "reasoning_effort": "low"}
        following = {"message": "第二条", "model": TEST_MODEL_ID, "reasoning_effort": "max"}
        try:
            (await self.client.put(first, json=body)).raise_for_status()
            await asyncio.wait_for(self.block.wait(), 5)
            result = (await self.client.put(queued, json=following)).raise_for_status().json()
            self.assertEqual(result["queued_messages"][0]["model"]["reasoning_effort"], "max")
            for url, payload in ((first, body), (queued, following)):
                (await self.client.put(url, json=payload)).raise_for_status()
                conflict = await self.client.put(url, json={**payload, "reasoning_effort": "high"})
                self.assertEqual(conflict.status_code, 409)
        finally:
            self.release.set()
        await self.client.get(path + "/events")
        self.assertEqual([r["reasoning_effort"] for r in self.calls], ["low", "max"])
        turns = (await self.client.get(path)).json()["turns"]
        self.assertEqual([t["model"]["reasoning_effort"] for t in turns], ["low", "max"])
        self.assertIsNone(turns[-1]["switched_from"])


class EffortCapabilities(unittest.TestCase):
    def test_exact_names_snapshots_and_untrusted_metadata(self) -> None:
        self.assertTrue(effort_options("openai", "gpt-5.4-2026-03-05", None).accepts("none"))
        self.assertFalse(effort_options("openai", "gpt-5.4-pro", None).accepts("low"))
        self.assertFalse(effort_options("openai", "gpt-6.2-sol", None).accepts("none"))
        self.assertTrue(effort_options("openai", "o3-mini", None).accepts("medium"))
        self.assertIsNone(effort_options("openai", "gpt-5.4-unknown", None))
        self.assertIsNone(effort_options("compatible", "gpt-5.4", None))
        options = effort_options("compatible", "custom", {
            "supported_levels": ["low", {}, "future", "low", "none"], "default_level": "future",
        })
        self.assertEqual(options.supported_levels, ("low",))
        self.assertTrue(options.can_disable)
        self.assertIsNone(options.default_level)
