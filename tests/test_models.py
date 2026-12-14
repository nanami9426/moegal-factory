import asyncio
import base64
import json
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
import httpx2
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage

from moegal_factory.harness.agent import create_agent, create_provider, create_title_agent
from moegal_factory.models.catalog import ModelCatalog, ModelOption
from moegal_factory.config import Model
from moegal_factory.models.context import last_user_model, model_instructions, switched_from
from moegal_factory.models.usage import ContextBreakdown, ContextUsage
from tests.services import test_services
from tests.responses import response_reply
from moegal_factory.app import app

TEST_MODEL_ID = "test::test-vision"


class ModelCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def test_upstream_metadata_and_default_fallback(self):
        data = [
            {"id": "vision", "name": "Remote Vision", "supports_images": False, "context_window": 4000},
            {"id": "text", "name": "Remote Text", "input_modalities": ["text", "image"]},
            {"id": "multimodal", "input_modalities": ["text", "image"]},
            {"id": "deepseek-flash"},
        ]

        async def upstream(request: httpx2.Request) -> httpx2.Response:
            self.assertEqual(request.url.path, "/v1/models")
            return httpx2.Response(200, json={"object": "list", "data": [
                {"object": "model", "created": 1, "owned_by": "test", **row} for row in data
            ]})

        settings = Model(default_model="Gateway::vision", Gateway={"base_url": "https://gateway.test/v1", "api_key": "mock"})
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(upstream)) as client:
            catalog = ModelCatalog(settings, {"Gateway": create_provider("Gateway", settings.providers["Gateway"], client)})
            self.assertEqual(catalog.default_option, ModelOption(
                id="gateway::vision", name="Gateway · vision", supports_images=True,
                provider_id="gateway", provider_name="Gateway",
            ))
            listing = await catalog.load(refresh=True)
            self.assertEqual(listing.default_model, "gateway::vision")
            self.assertEqual([option.id for option in listing.models], ["gateway::" + row["id"] for row in data])
            self.assertEqual(listing.models[0].context_window, 4000)
            self.assertEqual([option.supports_images for option in listing.models], [False, True, True, True])
            self.assertFalse(catalog.create_model(listing.models[0]).profile["supports_image_input"])
            self.assertTrue(catalog.create_model(listing.models[1]).profile["supports_image_input"])
            data.pop(0)
            self.assertEqual((await catalog.load(refresh=False)).default_model, "gateway::vision")
            self.assertEqual((await catalog.load(refresh=True)).default_model, "gateway::text")
            self.assertEqual(catalog.default_option.id, "gateway::vision")

    async def test_sdk_vision_metadata_and_unknown_default(self):
        settings = Model(default_model="Gateway::unknown", Gateway={"base_url": "https://gateway.test/v1", "api_key": "mock"})

        async def upstream(request):
            return httpx2.Response(200, json={"object": "list", "data": [
                {"id": "sdk-vision", "object": "model", "owned_by": "test", "created": 0, "supports_images": False,
                 "input_modalities": ["text", "image"]},
                {"id": "text-only", "object": "model", "owned_by": "test", "created": 0, "input_modalities": ["text"]},
                {"id": "sdk-text-only", "object": "model", "owned_by": "test", "created": 0},
                {"id": "sdk-support", "object": "model", "owned_by": "test", "created": 0},
                {"id": "unknown", "object": "model", "owned_by": "test", "created": 0},
            ]})

        async with httpx2.AsyncClient(transport=httpx2.MockTransport(upstream)) as client:
            provider = create_provider("Gateway", settings.providers["Gateway"], client)
            profiles = {
                "sdk-vision": {"supports_image_input": True},
                "text-only": {"supports_image_input": True},
                "sdk-text-only": {"supports_image_input": False},
                "sdk-support": {"supports_image_input": True},
            }
            with patch.object(provider, "model_profile", side_effect=lambda model_id: profiles.get(model_id, {})):
                catalog = ModelCatalog(settings, {"Gateway": provider})
                self.assertTrue(catalog.default_option.supports_images)
                listing = await catalog.load(refresh=True)
                self.assertEqual([option.supports_images for option in listing.models], [False, False, False, True, True])
                self.assertTrue(ModelOption(id="unknown", name="Unknown").supports_images)

    async def test_configured_adapters_and_title_use_same_upstream(self):
        for adapter in ("Gateway", "OpenAI", "DeepSeek"):
            with self.subTest(adapter=adapter):
                calls = []

                async def upstream(request: httpx2.Request) -> httpx2.Response:
                    path = "responses" if adapter == "OpenAI" else "chat/completions"
                    self.assertEqual(str(request.url), "https://gateway.test/v1/" + path)
                    self.assertEqual(request.headers["Authorization"], "Bearer mock-key")
                    body = json.loads(request.content)
                    calls.append(body["model"])
                    if adapter == "OpenAI":
                        self.assertFalse(body["store"])
                        return response_reply(body)
                    return httpx2.Response(200, json={
                        "id": "response", "object": "chat.completion", "created": 1, "model": body["model"],
                        "choices": [{"index": 0, "finish_reason": "stop", "message": {
                            "role": "assistant", "content": "完成",
                        }}],
                    })

                settings = Model.model_validate({"default_model": f"{adapter}::custom-default",
                                                 adapter: {"api_key": "mock-key", "base_url": "https://gateway.test/v1"}})
                async with httpx2.AsyncClient(transport=httpx2.MockTransport(upstream)) as client:
                    provider = create_provider(adapter, settings.providers[adapter], client)
                    self.assertEqual(provider.client.max_retries, 0)
                    catalog = ModelCatalog(settings, {adapter: provider})
                    async with create_agent(catalog) as agent, create_title_agent(catalog) as title:
                        self.assertEqual((await agent.run("你好")).output, "完成")
                        self.assertEqual((await title.run("概括问答")).output, "完成")
                    self.assertEqual(calls, ["custom-default", "custom-default"])


class MultipleProvidersTests(unittest.IsolatedAsyncioTestCase):
    async def test_distinct_keys_and_model_ids_across_providers(self):
        settings = Model(
            default_model="DeepSeek::shared-chat",
            DeepSeek={"base_url": "https://primary.test/v1", "api_key": "primary-key"},
            OpenAI={"base_url": "https://openai.test/v1", "api_key": "secondary-key"},
            Disabled={"base_url": "https://disabled.test/v1"},
        )
        keys = {"primary.test": "primary-key", "openai.test": "secondary-key"}
        calls = []
        unavailable = set()
        slow_started, release = asyncio.Event(), asyncio.Event()

        async def upstream(request: httpx2.Request) -> httpx2.Response:
            host = request.url.host
            self.assertIn(host, keys)
            self.assertEqual(request.headers["Authorization"], "Bearer " + keys[host])
            if request.url.path == "/v1/models":
                if host in unavailable:
                    return httpx2.Response(503, json={"error": {"message": keys[host]}})
                return httpx2.Response(200, json={"object": "list", "data": [
                    {"id": "shared-chat", "name": "Shared", "object": "model", "created": 1, "owned_by": host,
                     "supports_images": host == "openai.test"}
                ]})
            body = json.loads(request.content)
            self.assertEqual(body["model"], "shared-chat")
            calls.append((host, body))
            if host == "openai.test":
                self.assertEqual(request.url.path, "/v1/responses")
                self.assertIn("input", body)
                self.assertNotIn("messages", body)
                return response_reply(body, host)
            self.assertEqual(request.url.path, "/v1/chat/completions")
            base = {"id": "answer", "created": 1, "model": body["model"]}
            if body.get("stream"):
                if any(m.get("content") == "slow" for m in body["messages"]) and not slow_started.is_set():
                    slow_started.set()
                    await release.wait()
                chunk = {**base, "object": "chat.completion.chunk", "choices": [
                    {"index": 0, "finish_reason": "stop", "delta": {"content": host}},
                ]}
                return httpx2.Response(200, headers={"Content-Type": "text/event-stream"},
                                       content="data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n")
            return httpx2.Response(200, json={**base, "object": "chat.completion", "choices": [
                {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": host}},
            ]})

        await self.enterAsyncContext(test_services(model=settings))
        self.enterContext(patch("moegal_factory.app.create_async_httpx2_client",
                                side_effect=lambda: httpx2.AsyncClient(transport=httpx2.MockTransport(upstream))))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        client = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test"))
        (await client.post("/auth/register", json={"username": "tester", "password": "test-password"})).raise_for_status()
        listing = (await client.get("/models")).raise_for_status().json()
        self.assertEqual(listing["default_model"], "deepseek::shared-chat")
        self.assertEqual([(m["id"], m["provider_name"], m["supports_images"]) for m in listing["models"]],
                         [("deepseek::shared-chat", "DeepSeek", False), ("openai::shared-chat", "OpenAI", True)])
        self.assertEqual((await client.post("/chat", json={"message": "old id", "model": "shared-chat"})).status_code, 422)
        reply = (await client.post("/chat", json={"message": "hello"})).raise_for_status().json()
        self.assertEqual(reply["reply"], "primary.test")
        session_id = reply["session_id"]
        path = f"/sessions/{session_id}"
        switched = (await client.post("/chat", json={
            "session_id": session_id, "message": "secondary-key", "model": "openai::shared-chat",
        })).raise_for_status().json()
        self.assertEqual(switched["reply"], "openai.test")
        detail = (await client.get(path)).raise_for_status().json()
        self.assertEqual(detail["turns"][-1]["model"]["id"], "openai::shared-chat")
        self.assertEqual(detail["turns"][-1]["switched_from"]["id"], "deepseek::shared-chat")
        trajectory = (await client.get(path + "/trajectory")).raise_for_status().json()["items"]
        event = next(e for e in reversed(trajectory) if e["kind"] == "model" and e["purpose"] == "回复")
        # 所有供应商的密钥都必须脱敏。
        event_detail = (await client.get(path + "/trajectory/" + event["id"])).raise_for_status().text
        self.assertNotIn("secondary-key", event_detail)
        self.assertIn("已隐藏", event_detail)

        slow_id, queued_id = str(uuid4()), str(uuid4())
        try:
            (await client.put(path + "/turns/" + slow_id, json={"message": "slow"})).raise_for_status()
            await asyncio.wait_for(slow_started.wait(), 5)
            queued = (await client.put(path + "/turns/" + queued_id, json={
                "message": "queued", "model": "openai::shared-chat",
            })).raise_for_status().json()
            self.assertEqual(queued["queued_messages"][0]["model"]["id"], "openai::shared-chat")
        finally:
            release.set()
        (await client.get(path + "/events")).raise_for_status()
        detail = (await client.get(path)).raise_for_status().json()
        self.assertEqual(detail["turns"][-1]["assistant"], "openai.test")
        self.assertEqual(detail["turns"][-1]["model"]["id"], "openai::shared-chat")
        self.assertTrue(any(host == "primary.test" and not body.get("stream") for host, body in calls))

        unavailable.add("openai.test")
        partial = (await client.get("/models")).raise_for_status().json()
        self.assertEqual(partial["unavailable_providers"], ["OpenAI"])
        self.assertEqual([m["id"] for m in partial["models"]], ["deepseek::shared-chat"])
        self.assertEqual((await client.post("/chat", json={"message": "still works", "model": "deepseek::shared-chat"})).status_code, 200)
        unavailable.add("primary.test")
        failed = await client.get("/models")
        self.assertEqual(failed.status_code, 502)
        self.assertNotIn("primary-key", failed.text)
        self.assertNotIn("secondary-key", failed.text)

        # 已入队的供应商后来被禁用时，保留失败轮次，且不阻塞其它供应商的消息。
        unavailable.clear()
        (await client.get("/models")).raise_for_status()
        slow_started.clear()
        release.clear()
        removed_id, next_id = str(uuid4()), str(uuid4())
        try:
            (await client.put(path + "/turns/" + str(uuid4()), json={"message": "slow"})).raise_for_status()
            await asyncio.wait_for(slow_started.wait(), 5)
            (await client.put(path + "/turns/" + removed_id, json={"message": "removed", "model": "openai::shared-chat"})).raise_for_status()
            (await client.put(path + "/turns/" + next_id, json={"message": "next", "model": "deepseek::shared-chat"})).raise_for_status()
            app.state.catalog = ModelCatalog(Model(default_model=settings.default_model, DeepSeek=settings.providers["DeepSeek"]),
                                             {"DeepSeek": app.state.agent.model.provider})
        finally:
            release.set()
        (await client.get(path + "/events")).raise_for_status()
        detail = (await client.get(path)).raise_for_status().json()
        failed_turn = next(turn for turn in detail["turns"] if turn["id"] == removed_id)
        self.assertEqual((failed_turn["status"], failed_turn["error"], failed_turn["model"]["id"]),
                         ("failed", "model_unavailable", "openai::shared-chat"))
        self.assertEqual(next(turn for turn in detail["turns"] if turn["id"] == next_id)["assistant"], "primary.test")

    async def test_single_provider_can_be_the_default(self):
        settings = Model(default_model="OpenAI::custom-model", OpenAI={"base_url": "https://openai.test/v1", "api_key": "mock-key"})

        async def upstream(request: httpx2.Request) -> httpx2.Response:
            self.assertEqual(request.url.host, "openai.test")
            self.assertEqual(request.headers["Authorization"], "Bearer mock-key")
            body = json.loads(request.content)
            self.assertEqual(body["model"], "custom-model")
            self.assertEqual(request.url.path, "/v1/responses")
            return response_reply(body, "OK")

        async with httpx2.AsyncClient(transport=httpx2.MockTransport(upstream)) as client:
            catalog = ModelCatalog(settings, {"OpenAI": create_provider("OpenAI", settings.providers["OpenAI"], client)})
            self.assertEqual(catalog.configured_default.id, "openai::custom-model")
            self.assertEqual(catalog.configured_default.provider_name, "OpenAI")
            async with create_agent(catalog) as agent, create_title_agent(catalog) as title:
                self.assertEqual((await agent.run("hello")).output, "OK")
                self.assertEqual((await title.run("title")).output, "OK")


class ModelContextTests(unittest.TestCase):
    def test_identity_uses_only_the_upstream_model_name(self):
        for option, expected in (
            (ModelOption(id="deepseek::deepseek-flash", name="DeepSeek · DeepSeek-V4.1-Flash",
                         provider_name="DeepSeek"), "你是DeepSeek-V4.1-Flash。"),
            (ModelOption(id="test::model", name="Test · Model · Preview", provider_name="Test"),
             "你是Model · Preview。"),
            (ModelOption(id="test::model", name="", provider_name="Test"), "你是model。"),
        ):
            with self.subTest(option=option):
                self.assertTrue(model_instructions(option).startswith(expected))

    def test_identity_and_switch_wording_with_an_intervening_task_update(self):
        a = ModelOption(id="a", name="模型 A")
        b = ModelOption(id="b", name="模型 B")
        c = ModelOption(id="c", name="模型 C")
        history = [ModelResponse(parts=[TextPart("我是 Claude。")], metadata={"moegal_model": a.model_dump()})]
        self.assertTrue(model_instructions(b).startswith("你是模型 B。"))
        history.append(ModelResponse(parts=[TextPart("后台任务完成。")],
                                     metadata={"moegal_model": b.model_dump(), "moegal_task_update": True}))
        self.assertEqual(last_user_model(history), a)
        self.assertIsNone(switched_from(last_user_model(history), a))
        self.assertEqual(switched_from(last_user_model(history), c), a)


class ContextUsageTests(unittest.IsolatedAsyncioTestCase):
    def test_legacy_openai_zero_does_not_turn_missing_gateway_usage_into_zero(self) -> None:
        for provider, expected in (("openai", 0), ("gateway", None)):
            with self.subTest(provider=provider):
                model = ModelOption(id=f"{provider}::shared", name="Shared", provider_id=provider)
                response = ModelResponse(
                    parts=[TextPart("旧回复")],
                    provider_name=provider,
                    usage=RequestUsage(input_tokens=1353, cache_read_tokens=0, cache_write_tokens=1169),
                )
                self.assertEqual(ContextUsage.from_response(response, model).cache_read_tokens, expected)

    async def test_multi_step_breakdown_uses_final_request(self):
        def respond(messages, info):
            if isinstance(messages[-1].parts[-1], ToolReturnPart):
                return ModelResponse(parts=[TextPart("完成")], usage=RequestUsage(input_tokens=1000, output_tokens=12))
            return ModelResponse(parts=[ToolCallPart("read_note", {})], usage=RequestUsage(input_tokens=250, output_tokens=10))

        agent = Agent(FunctionModel(respond), instructions="请读取项目笔记。", capabilities=[ContextBreakdown()])

        @agent.tool_plain
        def read_note() -> str:
            """读取笔记。"""
            return "项目笔记"

        reply = await agent.run("继续")
        model = ModelOption(id=TEST_MODEL_ID, name="Flash")
        usage = ContextUsage.from_response(reply.response, model)
        self.assertEqual((usage.input_tokens, usage.output_tokens), (1000, 12))
        self.assertGreater(usage.system_tokens, 0)
        self.assertGreater(usage.tool_tokens, 0)
        self.assertLessEqual(usage.system_tokens + usage.tool_tokens, usage.input_tokens)
        self.assertIsNone(usage.cache_read_tokens)
        # An older stored response has actual usage but no category estimates.
        legacy = ContextUsage.from_response(ModelResponse(parts=[TextPart("旧回复")], usage=RequestUsage(input_tokens=100)), model)
        self.assertIsNone(legacy.system_tokens)
        self.assertIsNone(legacy.tool_tokens)


class ModelSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await self.enterAsyncContext(test_services(model=Model(
            default_model=TEST_MODEL_ID, Test={"base_url": "https://upstream.test/v1", "api_key": "offline-test"},
        )))
        title_agent = Agent(FunctionModel(lambda messages, info: ModelResponse(parts=[TextPart("角色")])))
        self.enterContext(patch("moegal_factory.app.create_title_agent", return_value=title_agent))
        self.options = {"test::test-text": "Test · Text Model", TEST_MODEL_ID: "Test · Vision Model"}
        self.catalog_down = False
        self.windows = {}
        self.reported_usage = None
        self.removed_model = None
        self.chat_calls = []
        self.system_prompts = []
        self.wire_messages = []
        self.slow_started = asyncio.Event()
        self.resume = asyncio.Event()
        self.enterContext(patch("moegal_factory.app.create_async_httpx2_client",
                                side_effect=lambda: httpx2.AsyncClient(transport=httpx2.MockTransport(self.upstream))))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        )

        (await self.client.post("/auth/register", json={"username": "tester", "password": "test-password"})).raise_for_status()

    async def upstream(self, request: httpx2.Request) -> httpx2.Response:
        self.assertEqual(request.url.host, "upstream.test")
        self.assertEqual(request.headers["Authorization"], "Bearer offline-test")
        if request.url.path == "/v1/models":
            if self.catalog_down:
                return httpx2.Response(503, json={"error": {"message": "upstream details"}})
            return httpx2.Response(200, json={"object": "list", "data": [
                {"id": id_.split("::", 1)[1], "name": name.removeprefix("Test · ") if name else None, "object": "model", "owned_by": "test", "created": 0,
                 "context_window": self.windows.get(id_), "supports_images": id_ == TEST_MODEL_ID}
                for id_, name in self.options.items()
            ]})
        self.assertEqual(request.url.path, "/v1/chat/completions")
        body = json.loads(request.content)
        model = body["model"]
        self.assertNotIn("::", model)
        self.wire_messages.append(body["messages"])
        prompts = [m["content"] for m in body["messages"] if m["role"] == "user" and isinstance(m.get("content"), str)]
        self.chat_calls.append(("test::" + model, prompts))
        self.system_prompts.append("\n".join(m["content"] for m in body["messages"] if m["role"] in {"system", "developer"}))
        if "test::" + model == self.removed_model:
            return httpx2.Response(404, json={"error": {"message": "Model not found", "code": "model_not_found"}})
        if "慢一轮" in prompts and not self.slow_started.is_set():
            self.slow_started.set()
            await self.resume.wait()
        if body.get("stream"):
            chunk = {"id": "answer", "object": "chat.completion.chunk", "created": 1, "model": model,
                     "choices": [{"index": 0, "delta": {"content": "收到"}, "finish_reason": "stop"}]}
            chunks = [chunk]
            if self.reported_usage:
                self.assertTrue(body["stream_options"]["include_usage"])
                chunks.append({**chunk, "choices": [], "usage": self.reported_usage})
            content = "".join(f"data: {json.dumps(item)}\n\n" for item in chunks) + "data: [DONE]\n\n"
            return httpx2.Response(200, headers={"Content-Type": "text/event-stream"}, content=content)
        return httpx2.Response(200, json={
            "id": "answer", "object": "chat.completion", "created": 1, "model": model,
            "usage": self.reported_usage,
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": " / ".join(prompts),
            }}],
        })

    async def test_context_usage_from_both_transports_survives_reload_and_failure(self):
        self.windows = {TEST_MODEL_ID: 1048576, "test::test-text": 65536}
        self.reported_usage = {"prompt_tokens": 31454, "completion_tokens": 515, "total_tokens": 31969,
                               "prompt_cache_hit_tokens": 20736, "prompt_cache_miss_tokens": 10718}
        sid = (await self.client.post("/chat", json={"model": TEST_MODEL_ID, "message": "开始"})).json()["session_id"]
        path = f"/sessions/{sid}"
        previous = (await self.client.get(path)).json()["context_usage"]
        self.assertEqual((previous["input_tokens"], previous["output_tokens"], previous["cache_read_tokens"]),
                         (31454, 515, 20736))
        self.assertEqual(previous["model"]["context_window"], 1048576)
        self.assertGreater(previous["system_tokens"], 0)
        self.assertGreater(previous["tool_tokens"], 0)
        self.reported_usage = {"prompt_tokens": 900, "completion_tokens": 35, "total_tokens": 935, "prompt_cache_hit_tokens": 0}
        admitted = await self.client.put(f"{path}/turns/{uuid4()}", json={"message": "继续", "model": "test::test-text"})
        self.assertEqual(admitted.json()["context_usage"], previous)
        events = await self.client.get(path + "/events")
        snapshots = [json.loads(line[6:]) for line in events.text.splitlines() if line.startswith("data: ")]
        usage = snapshots[-1]["session"]["context_usage"]
        self.assertEqual((usage["input_tokens"], usage["output_tokens"], usage["cache_read_tokens"]), (900, 35, 0))
        self.assertEqual(usage["model"]["context_window"], 65536)
        self.assertGreater(usage["system_tokens"], 0)
        self.assertEqual((await self.client.get(path)).json()["context_usage"], usage)
        self.removed_model = TEST_MODEL_ID
        await self.client.put(f"{path}/turns/{uuid4()}", json={"message": "再试", "model": TEST_MODEL_ID})
        await self.client.get(path + "/events")
        self.assertEqual((await self.client.get(path)).json()["context_usage"], usage)

    async def test_model_visibility_is_per_account_and_does_not_filter_the_catalog(self) -> None:
        client = self.client
        path = "/auth/model-visibility"
        original = (await client.get("/auth/me")).raise_for_status().json()
        self.assertEqual(original["hidden_model_ids"], [])
        for hidden in ([""], ["test::\x00"], list(self.options)):
            response = await client.put(path, json={"hidden_model_ids": hidden})
            self.assertEqual(response.status_code, 422)
        payload = {"hidden_model_ids": [TEST_MODEL_ID]}
        changed = (await client.put(path, json=payload)).raise_for_status().json()
        self.assertEqual(changed, {**original, **payload})
        self.options["test::new"] = "Test · New"
        listing = (await client.get("/models")).raise_for_status().json()
        self.assertEqual([model["id"] for model in listing["models"]], list(self.options))
        self.assertEqual((await client.get("/auth/me")).json(), changed)

        other = await client.post("/auth/register", json={"username": "another", "password": "test-password"})
        self.assertEqual(other.raise_for_status().json()["hidden_model_ids"], [])
        reset = {"hidden_model_ids": []}
        stale = await client.put(path, json=reset, headers={"X-Moegal-User": original["id"]})
        self.assertEqual(stale.status_code, 401)
        await client.post("/auth/logout")
        self.assertEqual((await client.put(path, json=reset)).status_code, 401)
        login = await client.post("/auth/login", json={"username": "tester", "password": "test-password"})
        self.assertEqual(login.json(), changed)
        self.catalog_down = True
        self.assertEqual((await client.put(path, json=reset)).json(), original)
        self.assertEqual((await client.get("/auth/me")).json(), original)

    async def test_live_catalog_refresh_and_defaults(self):
        catalog = (await self.client.get("/models")).json()
        self.assertEqual(catalog["default_model"], TEST_MODEL_ID)
        self.assertEqual(catalog["models"], [{"id": k, "name": v, "supports_images": k == TEST_MODEL_ID,
                                              "provider_id": "test", "provider_name": "Test"}
                                             for k, v in self.options.items()])
        self.options = {"test::new-model": None}
        self.assertEqual((await self.client.get("/models")).json(), {
            "default_model": "test::new-model", "models": [{"id": "test::new-model", "name": "Test · new-model", "supports_images": False,
                                                       "provider_id": "test", "provider_name": "Test"}],
        })
        self.options = {}
        self.assertEqual((await self.client.get("/models")).json(), {"default_model": None, "models": []})

    async def test_images_admission_preview_history_and_model_switch(self):
        from tests.test_images import png

        first, second = png("red"), png("blue")
        refs = []
        for name, raw in (("first.png", first), ("brief.txt", b"note"), ("second.png", second)):
            response = await self.client.post("/uploads/drafts", params={"name": name, "size": len(raw)}, content=raw)
            refs.append(response.raise_for_status().json())
        self.assertEqual(refs[0]["media_type"], "image/png")
        self.assertNotIn("media_type", refs[1])
        preview = await self.client.get(f"/uploads/drafts/{refs[0]['id']}/preview")
        self.assertEqual(preview.raise_for_status().headers["content-type"], "image/png")
        ids = [ref["id"] for ref in refs]
        path = f"/sessions/{uuid4()}"
        turn = path + "/turns/" + str(uuid4())
        body = {"create_session": True, "message": "慢一轮", "attachment_ids": ids}
        rejected = await self.client.put(turn, json={**body, "model": "test::test-text"})
        self.assertEqual(rejected.status_code, 422)
        self.assertEqual((await self.client.get(f"/uploads/drafts/{ids[0]}/preview")).status_code, 200)
        admitted = await self.client.put(turn, json={**body, "model": TEST_MODEL_ID})
        self.assertEqual([f.get("image_index") for f in admitted.raise_for_status().json()["turns"][0]["attachments"]],
                         [1, None, 2])
        pool = app.state.sessions.workspaces.pool
        third = png("green")
        queued_id = str(uuid4())
        try:
            await asyncio.wait_for(self.slow_started.wait(), 10)
            checkpoints = await pool.fetch("SELECT frontier,settled FROM moegal_run_checkpoints")
            self.assertTrue(checkpoints)
            persisted = "".join((row["frontier"] or "") + (row["settled"] or "") for row in checkpoints)
            self.assertIn("moegal-image://upload/", persisted)
            self.assertNotIn(base64.b64encode(first).decode(), persisted)
            queued_ref = (await self.client.post("/uploads/drafts", params={"name": "third.png", "size": len(third)},
                                                 content=third)).raise_for_status().json()
            queued = await self.client.put(path + "/turns/" + queued_id, json={
                "attachment_ids": [queued_ref["id"]], "model": TEST_MODEL_ID,
            })
            self.assertEqual(queued.raise_for_status().json()["queued_messages"][0]["attachments"][0]["image_index"], 1)
        finally:
            self.resume.set()
        (await self.client.get(path + "/events")).raise_for_status()
        detail = (await self.client.get(path)).raise_for_status().json()
        self.assertEqual(detail["turns"][0]["status"], "completed")
        self.assertEqual(detail["turns"][0]["user"], body["message"])
        self.assertEqual([f.get("image_index") for f in detail["turns"][0]["attachments"]], [1, None, 2])
        self.assertEqual(detail["turns"][1]["user"], "")
        self.assertEqual(detail["turns"][1]["attachments"][0]["image_index"], 1)

        def pixels(messages):
            return [base64.b64decode(part["image_url"]["url"].split(",", 1)[1])
                    for message in messages if isinstance(message.get("content"), list)
                    for part in message["content"] if part["type"] == "image_url"]
        self.assertIn([first, second], [pixels(messages) for messages in self.wire_messages])
        self.assertIn([first, second, third], [pixels(messages) for messages in self.wire_messages])
        entries = await pool.fetch("SELECT message FROM moegal_conv_messages")
        saved = "".join(row["message"] for row in entries)
        self.assertIn("moegal-image://upload/", saved)
        self.assertNotIn(base64.b64encode(first).decode(), saved)
        self.assertEqual((await self.client.get(f"{path}/uploads/{ids[0]}/preview")).status_code, 200)
        await self.client.delete(f"{path}/uploads/{ids[0]}")
        self.assertEqual((await self.client.get(f"{path}/uploads/{ids[0]}/preview")).status_code, 404)
        sid = path.split("/")[-1]
        (await self.client.post("/chat", json={"session_id": sid, "model": "test::test-text", "message": "继续"})).raise_for_status()
        self.assertEqual(pixels(self.wire_messages[-1]), [])
        (await self.client.post("/chat", json={"session_id": sid, "model": TEST_MODEL_ID, "message": "再看看"})).raise_for_status()
        self.assertEqual(pixels(self.wire_messages[-1]), [second, third])
        self.assertTrue((await self.client.get(path)).json()["turns"][0]["attachments"][0]["deleted"])

    async def test_default_chat_works_during_catalog_failure(self):
        self.catalog_down = True
        result = await self.client.get("/models")
        self.assertEqual(result.status_code, 502)
        self.assertNotIn("upstream details", result.text)
        reply = await self.client.post("/chat", json={"message": "你好"})
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(set(reply.json()), {"session_id", "reply"})
        self.assertEqual(self.chat_calls, [(TEST_MODEL_ID, ["你好"])])
        self.assertIn("你是test-vision。", self.system_prompts[0])
        self.removed_model = TEST_MODEL_ID
        default_failure = await self.client.post("/chat", json={"message": "再试一次"})
        self.assertEqual(default_failure.status_code, 502)

    async def test_reselect_after_withdrawn_model_keeps_history(self):
        first = await self.client.post("/chat", json={"message": "小夏", "model": TEST_MODEL_ID})
        sid = first.json()["session_id"]
        turn = {"message": "叫什么", "model": "test::test-text", "session_id": sid}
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
        turn["model"] = TEST_MODEL_ID
        retry = await self.client.post("/chat", json=turn)
        self.assertEqual(retry.json(), {"session_id": sid, "reply": "小夏 / 叫什么"})
        self.assertNotIn("切换到", self.system_prompts[-1])
        self.assertEqual([m["content"] for m in self.wire_messages[-1] if m["role"] == "user" and isinstance(m.get("content"), str)], ["小夏", "叫什么"])
        turns = (await self.client.get(f"/sessions/{sid}")).json()["turns"]
        self.assertEqual([t["switched_from"] for t in turns], [None, None])

    async def test_model_and_history_are_scoped_to_each_request(self):
        first = await self.client.post("/chat", json={"message": "小夏", "model": TEST_MODEL_ID})
        sid = first.json()["session_id"]
        async with asyncio.TaskGroup() as group:
            slow = group.create_task(self.client.post("/chat", json={
                "message": "慢一轮", "model": "test::test-text", "session_id": sid,
            }))
            try:
                async with asyncio.timeout(5):
                    await self.slow_started.wait()
                    other = await self.client.post("/chat", json={"message": "小冬", "model": TEST_MODEL_ID})
                    self.assertNotEqual(other.json()["session_id"], sid)
                    self.assertEqual(other.json()["reply"], "小冬")
            finally:
                self.resume.set()
        notice = "模型已从 Test · Vision Model 切换到 Test · Text Model。"
        self.assertEqual(slow.result().json(), {"session_id": sid, "reply": f"小夏 / 慢一轮 / {notice}"})
        turns = (await self.client.get(f"/sessions/{sid}")).json()["turns"]
        self.assertEqual([turn["model"]["name"] for turn in turns], ["Test · Vision Model", "Test · Text Model"])
        self.assertEqual([turn["user"] for turn in turns], ["小夏", "慢一轮"])
        self.assertEqual(self.chat_calls, [
            (TEST_MODEL_ID, ["小夏"]), ("test::test-text", ["小夏", "慢一轮", notice]), (TEST_MODEL_ID, ["小冬"]),
        ])
        for instructions in (self.system_prompts[0], self.system_prompts[2]):
            self.assertIn("你是Vision Model。", instructions)
            self.assertNotIn("切换到", instructions)
        self.assertIn("你是Text Model。", self.system_prompts[1])
        self.assertNotIn("切换到", self.system_prompts[1])
        switched = self.wire_messages[1]
        self.assertEqual(switched[-2:], [{"role": "user", "content": "慢一轮"},
                                         {"role": "user", "content": notice}])
        self.assertEqual(turns[1]["switched_from"], turns[0]["model"])
        (await self.client.post("/chat", json={"session_id": sid, "model": "test::test-text", "message": "同一模型"})).raise_for_status()
        self.assertEqual(self.wire_messages[-1][:len(switched)], switched)
        self.assertEqual(self.wire_messages[-1][-1], {"role": "user", "content": "同一模型"})
        # A provider rename changes the current display name without changing the selected model.
        self.options["test::test-text"] = "Test · renamed provider model"
        await self.client.get("/models")
        (await self.client.post("/chat", json={"session_id": sid, "model": "test::test-text", "message": "继续"})).raise_for_status()
        self.assertIn("你是renamed provider model。", self.system_prompts[-1])
        self.assertNotIn("切换到", self.system_prompts[-1])
        self.assertIsNone((await self.client.get(f"/sessions/{sid}")).json()["turns"][-1]["switched_from"])

    async def test_queued_model_uses_the_last_reply_at_dispatch(self):
        self.options["test::model-c"] = "Test · 模型 C"
        first = await self.client.post("/chat", json={"message": "开始", "model": TEST_MODEL_ID})
        path = "/sessions/" + first.json()["session_id"]
        try:
            admitted = (await self.client.put(f"{path}/turns/{uuid4()}", json={"message": "慢一轮", "model": "test::test-text"})).json()
            self.assertEqual(admitted["turns"][-1]["status"], "streaming")
            self.assertEqual(admitted["turns"][-1]["switched_from"], admitted["last_reply_model"])
            self.assertEqual(admitted["last_reply_model"]["id"], TEST_MODEL_ID)
            await asyncio.wait_for(self.slow_started.wait(), 5)
            queued = await self.client.put(f"{path}/turns/{uuid4()}", json={"message": "排队", "model": "test::model-c"})
            self.assertEqual(queued.json()["queued_messages"][0]["model"]["id"], "test::model-c")
            cancel_id = uuid4()
            (await self.client.put(f"{path}/turns/{cancel_id}", json={"message": "取消", "model": TEST_MODEL_ID})).raise_for_status()
            (await self.client.delete(f"{path}/queued-messages/{cancel_id}")).raise_for_status()
        finally:
            self.resume.set()
        await self.client.get(path + "/events")
        turns = (await self.client.get(path)).json()["turns"]
        self.assertEqual([t["status"] for t in turns], ["completed"] * 3)
        self.assertEqual([t["switched_from"] for t in turns], [None, turns[0]["model"], turns[1]["model"]])
        self.assertEqual(len(self.system_prompts), 3)
        self.assertIn("你是模型 C。", self.system_prompts[-1])
        self.assertEqual(self.wire_messages[-1][-1], {"role": "user", "content": "模型已从 Test · Text Model 切换到 Test · 模型 C。"})
        self.assertNotIn("Test · Vision Model", self.system_prompts[-1])

    async def test_withdrawn_stream_model_can_be_followed_by_a_default_reply(self):
        self.removed_model = "test::test-text"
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
        self.assertEqual([turn["switched_from"] for turn in detail["turns"]], [None, None])
        # The older question finishes last when retried. Its position in the UI stays the same.
        self.removed_model = None
        (await self.client.put(url, json={**body, "create_session": False, "attempt": 2})).raise_for_status()
        await self.client.get(f"/sessions/{sid}/events")
        detail = (await self.client.get(f"/sessions/{sid}")).json()
        retried, earlier_reply = detail["turns"]
        self.assertEqual(detail["last_reply_model"], retried["model"])
        self.assertEqual(retried["switched_from"], earlier_reply["model"])
        self.assertIsNone(earlier_reply["switched_from"])
        self.assertEqual(self.wire_messages[-1][-1]["content"], "模型已从 Test · Vision Model 切换到 Test · Text Model。")
        (await self.client.post("/chat", json={"session_id": sid, "message": "再问一次", "model": TEST_MODEL_ID})).raise_for_status()
        self.assertEqual(self.wire_messages[-1][-1]["content"], "模型已从 Test · Text Model 切换到 Test · Vision Model。")
