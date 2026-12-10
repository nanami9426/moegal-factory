import asyncio
import base64
import json
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
from openai import AsyncOpenAI
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.providers.deepseek import DeepSeekProvider
from pydantic_ai.usage import RequestUsage

from moegal_factory.models.catalog import DEFAULT_MODEL, ModelOption
from moegal_factory.models.context import last_user_model, model_instructions, switched_from
from moegal_factory.models.usage import ContextBreakdown, ContextUsage
from tests.services import test_services
from moegal_factory.app import app


class ModelContextTests(unittest.TestCase):
    def test_identity_and_switch_wording_with_an_intervening_task_update(self):
        a = ModelOption(id="a", name="模型 A")
        b = ModelOption(id="b", name="模型 B")
        c = ModelOption(id="c", name="模型 C")
        history = [ModelResponse(parts=[TextPart("我是 Claude。")], metadata={"moegal_model": a.model_dump()})]
        self.assertTrue(model_instructions(b).startswith("你是 模型 B。"))
        history.append(ModelResponse(parts=[TextPart("后台任务完成。")],
                                     metadata={"moegal_model": b.model_dump(), "moegal_task_update": True}))
        self.assertEqual(last_user_model(history), a)
        self.assertIsNone(switched_from(last_user_model(history), a))
        self.assertEqual(switched_from(last_user_model(history), c), a)


class ContextUsageTests(unittest.IsolatedAsyncioTestCase):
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
        model = ModelOption(id=DEFAULT_MODEL, name="Flash")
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
        await self.enterAsyncContext(test_services())
        title_agent = Agent(FunctionModel(lambda messages, info: ModelResponse(parts=[TextPart("角色")])))
        self.enterContext(patch("moegal_factory.app.create_title_agent", return_value=title_agent))
        self.options = {"deepseek-v4-pro": "DeepSeek Pro", DEFAULT_MODEL: "DeepSeek Flash"}
        self.catalog_down = False
        self.windows = {}
        self.reported_usage = None
        self.removed_model = None
        self.chat_calls = []
        self.system_prompts = []
        self.wire_messages = []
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
                {"id": id_, "name": name, "object": "model", "owned_by": "deepseek", "created": 0,
                 "context_window": self.windows.get(id_)}
                for id_, name in self.options.items()
            ]})
        self.assertEqual(request.url.path, "/chat/completions")
        body = json.loads(request.content)
        model = body["model"]
        self.wire_messages.append(body["messages"])
        prompts = [m["content"] for m in body["messages"] if m["role"] == "user" and isinstance(m.get("content"), str)]
        self.chat_calls.append((model, prompts))
        self.system_prompts.append("\n".join(m["content"] for m in body["messages"] if m["role"] in {"system", "developer"}))
        if model == self.removed_model:
            return httpx.Response(404, json={"error": {"message": "Model not found", "code": "model_not_found"}})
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
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=content)
        return httpx.Response(200, json={
            "id": "answer", "object": "chat.completion", "created": 1, "model": model,
            "usage": self.reported_usage,
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": " / ".join(prompts),
            }}],
        })

    async def test_context_usage_from_both_transports_survives_reload_and_failure(self):
        self.windows = {DEFAULT_MODEL: 1048576, "deepseek-v4-pro": 65536}
        self.reported_usage = {"prompt_tokens": 31454, "completion_tokens": 515, "total_tokens": 31969,
                               "prompt_cache_hit_tokens": 20736, "prompt_cache_miss_tokens": 10718}
        sid = (await self.client.post("/chat", json={"model": DEFAULT_MODEL, "message": "开始"})).json()["session_id"]
        path = f"/sessions/{sid}"
        previous = (await self.client.get(path)).json()["context_usage"]
        self.assertEqual((previous["input_tokens"], previous["output_tokens"], previous["cache_read_tokens"]),
                         (31454, 515, 20736))
        self.assertEqual(previous["model"]["context_window"], 1048576)
        self.assertGreater(previous["system_tokens"], 0)
        self.assertGreater(previous["tool_tokens"], 0)
        self.reported_usage = {"prompt_tokens": 900, "completion_tokens": 35, "total_tokens": 935, "prompt_cache_hit_tokens": 0}
        admitted = await self.client.put(f"{path}/turns/{uuid4()}", json={"message": "继续", "model": "deepseek-v4-pro"})
        self.assertEqual(admitted.json()["context_usage"], previous)
        events = await self.client.get(path + "/events")
        snapshots = [json.loads(line[6:]) for line in events.text.splitlines() if line.startswith("data: ")]
        usage = snapshots[-1]["session"]["context_usage"]
        self.assertEqual((usage["input_tokens"], usage["output_tokens"], usage["cache_read_tokens"]), (900, 35, 0))
        self.assertEqual(usage["model"]["context_window"], 65536)
        self.assertGreater(usage["system_tokens"], 0)
        self.assertEqual((await self.client.get(path)).json()["context_usage"], usage)
        self.removed_model = DEFAULT_MODEL
        await self.client.put(f"{path}/turns/{uuid4()}", json={"message": "再试", "model": DEFAULT_MODEL})
        await self.client.get(path + "/events")
        self.assertEqual((await self.client.get(path)).json()["context_usage"], usage)

    async def test_live_catalog_refresh_and_defaults(self):
        catalog = (await self.client.get("/models")).json()
        self.assertEqual(catalog["default_model"], DEFAULT_MODEL)
        self.assertEqual(catalog["models"], [{"id": k, "name": v, "supports_images": k == DEFAULT_MODEL}
                                             for k, v in self.options.items()])
        self.options = {"new-model": None}
        self.assertEqual((await self.client.get("/models")).json(), {
            "default_model": "new-model", "models": [{"id": "new-model", "name": "new-model", "supports_images": False}],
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
        rejected = await self.client.put(turn, json={**body, "model": "deepseek-v4-pro"})
        self.assertEqual(rejected.status_code, 422)
        self.assertEqual((await self.client.get(f"/uploads/drafts/{ids[0]}/preview")).status_code, 200)
        admitted = await self.client.put(turn, json={**body, "model": DEFAULT_MODEL})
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
                "attachment_ids": [queued_ref["id"]], "model": DEFAULT_MODEL,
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
        (await self.client.post("/chat", json={"session_id": sid, "model": "deepseek-v4-pro", "message": "继续"})).raise_for_status()
        self.assertEqual(pixels(self.wire_messages[-1]), [])
        (await self.client.post("/chat", json={"session_id": sid, "model": DEFAULT_MODEL, "message": "再看看"})).raise_for_status()
        self.assertEqual(pixels(self.wire_messages[-1]), [second, third])
        self.assertTrue((await self.client.get(path)).json()["turns"][0]["attachments"][0]["deleted"])

    async def test_legacy_chat_works_during_catalog_failure(self):
        self.catalog_down = True
        result = await self.client.get("/models")
        self.assertEqual(result.status_code, 502)
        self.assertNotIn("upstream details", result.text)
        reply = await self.client.post("/chat", json={"message": "你好"})
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(set(reply.json()), {"session_id", "reply"})
        self.assertEqual(self.chat_calls, [(DEFAULT_MODEL, ["你好"])])
        self.assertIn(f"你是 {DEFAULT_MODEL}。", self.system_prompts[0])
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
        self.assertNotIn("切换到", self.system_prompts[-1])
        self.assertEqual([m["content"] for m in self.wire_messages[-1] if m["role"] == "user" and isinstance(m.get("content"), str)], ["小夏", "叫什么"])
        turns = (await self.client.get(f"/sessions/{sid}")).json()["turns"]
        self.assertEqual([t["switched_from"] for t in turns], [None, None])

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
        notice = "模型已从 DeepSeek Flash 切换到 DeepSeek Pro。"
        self.assertEqual(slow.result().json(), {"session_id": sid, "reply": f"小夏 / 慢一轮 / {notice}"})
        turns = (await self.client.get(f"/sessions/{sid}")).json()["turns"]
        self.assertEqual([turn["model"]["name"] for turn in turns], ["DeepSeek Flash", "DeepSeek Pro"])
        self.assertEqual([turn["user"] for turn in turns], ["小夏", "慢一轮"])
        self.assertEqual(self.chat_calls, [
            (DEFAULT_MODEL, ["小夏"]), ("deepseek-v4-pro", ["小夏", "慢一轮", notice]), (DEFAULT_MODEL, ["小冬"]),
        ])
        for instructions in (self.system_prompts[0], self.system_prompts[2]):
            self.assertIn("你是 DeepSeek Flash。", instructions)
            self.assertNotIn("切换到", instructions)
        self.assertIn("你是 DeepSeek Pro。", self.system_prompts[1])
        self.assertNotIn("切换到", self.system_prompts[1])
        switched = self.wire_messages[1]
        self.assertEqual(switched[-2:], [{"role": "user", "content": "慢一轮"},
                                         {"role": "user", "content": notice}])
        self.assertEqual(turns[1]["switched_from"], turns[0]["model"])
        (await self.client.post("/chat", json={"session_id": sid, "model": "deepseek-v4-pro", "message": "同一模型"})).raise_for_status()
        self.assertEqual(self.wire_messages[-1][:len(switched)], switched)
        self.assertEqual(self.wire_messages[-1][-1], {"role": "user", "content": "同一模型"})
        # A provider rename changes the current display name without changing the selected model.
        self.options["deepseek-v4-pro"] = "renamed provider model"
        await self.client.get("/models")
        (await self.client.post("/chat", json={"session_id": sid, "model": "deepseek-v4-pro", "message": "继续"})).raise_for_status()
        self.assertIn("你是 renamed provider model。", self.system_prompts[-1])
        self.assertNotIn("切换到", self.system_prompts[-1])
        self.assertIsNone((await self.client.get(f"/sessions/{sid}")).json()["turns"][-1]["switched_from"])

    async def test_queued_model_uses_the_last_reply_at_dispatch(self):
        self.options["model-c"] = "模型 C"
        first = await self.client.post("/chat", json={"message": "开始", "model": DEFAULT_MODEL})
        path = "/sessions/" + first.json()["session_id"]
        try:
            admitted = (await self.client.put(f"{path}/turns/{uuid4()}", json={"message": "慢一轮", "model": "deepseek-v4-pro"})).json()
            self.assertEqual(admitted["turns"][-1]["status"], "streaming")
            self.assertEqual(admitted["turns"][-1]["switched_from"], admitted["last_reply_model"])
            self.assertEqual(admitted["last_reply_model"]["id"], DEFAULT_MODEL)
            await asyncio.wait_for(self.slow_started.wait(), 5)
            queued = await self.client.put(f"{path}/turns/{uuid4()}", json={"message": "排队", "model": "model-c"})
            self.assertEqual(queued.json()["queued_messages"][0]["model"]["id"], "model-c")
            cancel_id = uuid4()
            (await self.client.put(f"{path}/turns/{cancel_id}", json={"message": "取消", "model": DEFAULT_MODEL})).raise_for_status()
            (await self.client.delete(f"{path}/queued-messages/{cancel_id}")).raise_for_status()
        finally:
            self.resume.set()
        await self.client.get(path + "/events")
        turns = (await self.client.get(path)).json()["turns"]
        self.assertEqual([t["status"] for t in turns], ["completed"] * 3)
        self.assertEqual([t["switched_from"] for t in turns], [None, turns[0]["model"], turns[1]["model"]])
        self.assertEqual(len(self.system_prompts), 3)
        self.assertIn("你是 模型 C。", self.system_prompts[-1])
        self.assertEqual(self.wire_messages[-1][-1], {"role": "user", "content": "模型已从 DeepSeek Pro 切换到 模型 C。"})
        self.assertNotIn("DeepSeek Flash", self.system_prompts[-1])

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
        self.assertEqual(self.wire_messages[-1][-1]["content"], "模型已从 DeepSeek Flash 切换到 DeepSeek Pro。")
        (await self.client.post("/chat", json={"session_id": sid, "message": "再问一次", "model": DEFAULT_MODEL})).raise_for_status()
        self.assertEqual(self.wire_messages[-1][-1]["content"], "模型已从 DeepSeek Pro 切换到 DeepSeek Flash。")
