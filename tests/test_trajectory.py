import asyncio
import json
import unittest
from contextlib import AsyncExitStack
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import httpx2
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from moegal_factory.app import app
from tests.services import test_services


class TrajectoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await self.enterAsyncContext(test_services())
        self.bodies = []
        self.pending = asyncio.Event()
        self.release = asyncio.Event()
        self.enterContext(patch("moegal_factory.app.create_async_httpx2_client",
                                side_effect=lambda: httpx2.AsyncClient(transport=httpx2.MockTransport(self.upstream))))
        # Local fake provider; never contact a real upstream.
        from moegal_factory.harness.agent import create_provider
        self.enterContext(patch("moegal_factory.app.create_provider", side_effect=lambda key, client: create_provider("test-secret", client)))
        self.enterContext(patch("moegal_factory.app.create_title_agent", return_value=Agent(FunctionModel(
            lambda m, info: ModelResponse(parts=[TextPart("测试")])))))
        self.server = await self.enterAsyncContext(AsyncExitStack())
        await self.server.enter_async_context(app.router.lifespan_context(app))
        self.client, self.other = [await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test")) for _ in range(2)]
        for name, client in [("Alice", self.client), ("Bob", self.other)]:
            response = await client.post("/auth/register", json={"username": name, "password": "trace-password"})
            response.raise_for_status()
            if client is self.client:
                self.owner = response.json()["id"]

    async def upstream(self, request):
        data = json.loads(request.content)
        self.bodies.append(data)
        base = {"model": data["model"], "created": 1, "id": "answer"}
        if data["messages"][-1].get("content") == "重试" and len(self.bodies) == 1:
            return httpx2.Response(429, headers={"Retry-After": "0.01"}, json={"error": {
                "code": "rate_limit", "message": "try later test-service", "signature": "opaque-signature"}})
        if data.get("stream"):
            test = self
            class Body(httpx2.AsyncByteStream):
                async def __aiter__(self):
                    chunk = {**base, "object": "chat.completion.chunk",
                             "choices": [{"index": 0, "delta": {"content": "已收到"}, "finish_reason": None}]}
                    yield ("data: " + json.dumps(chunk) + "\n\n").encode()
                    test.pending.set()
                    await test.release.wait()
                    yield b"data: [DONE]\n\n"
            return httpx2.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Body())
        if (any(t.get("function", {}).get("name") == "read_file" for t in data.get("tools", []))
                and data["messages"][-1]["role"] != "tool"):
            msg = {"role": "assistant", "tool_calls": [{"id": "read-one", "type": "function", "function": {
                "name": "read_file", "arguments": json.dumps({"path": "a.md"})}}]}
        else:
            msg = {"role": "assistant", "content": "完成"}
        return httpx2.Response(200, json={**base, "object": "chat.completion", "choices": [{"index": 0, "message": msg,
            "finish_reason": "tool_calls" if "tool_calls" in msg else "stop"}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 4, "total_tokens": 24}})

    async def test_wire_tool_chain_persistence_and_ownership(self):
        project = (await self.client.post("/workspaces", json={"name": "轨迹测试"})).json()["id"]
        files = await app.state.workspaces.open(self.owner, UUID(project))
        await files.write_file("a.md", "可核对的正文", None)
        reply = await self.client.post("/chat", json={"message": "读取文件", "workspace_id": project})
        reply.raise_for_status()
        sid = reply.json()["session_id"]
        path = "/sessions/" + sid + "/trajectory"
        page = (await self.client.get(path)).json()
        instructions = next(r for r in page["items"] if r["label"] == "系统指令" and r["purpose"] == "回复")
        rows = [r for r in page["items"] if r["purpose"] == "回复" and r["kind"] != "context"]
        self.assertEqual([r["kind"] for r in rows], ["user", "model", "tool", "model"])
        first, tool, second = [(await self.client.get(path + "/" + r["id"])).json() for r in rows[1:]]
        self.assertEqual(first["source"], "上游")
        self.assertEqual(first["contexts"], second["contexts"])
        self.assertIn({"label": "系统指令", "id": instructions["id"]}, first["contexts"])
        self.assertEqual(tool["body"]["input"]["path"], "a.md")
        self.assertEqual(first["body"]["input"], self.bodies[0])
        self.assertEqual(second["body"]["input"], self.bodies[1])
        self.assertEqual(first["body"]["wire_response"]["choices"][0]["message"]["tool_calls"][0]["id"], tool["call_id"])
        self.assertEqual(tool["body"]["output"]["content"], "可核对的正文")
        self.assertEqual(second["body"]["input"]["messages"][-1]["tool_call_id"], "read-one")
        self.assertEqual(second["usage"]["input_tokens"], 20)
        self.assertNotIn("test-secret", str(first))
        for route in (path, path + "/" + rows[1]["id"], path + "/events"):
            self.assertEqual((await self.other.get(route)).status_code, 404)
        tail = (await self.client.get(path, params={"limit": 1})).json()
        prev = (await self.client.get(path, params={"before": tail["before"]})).json()
        self.assertNotIn(tail["items"][0]["id"], [r["id"] for r in prev["items"]])
        await self.server.aclose()
        async with app.router.lifespan_context(app):
            self.assertEqual((await self.client.get(path + "/" + second["id"])).json()["body"], second["body"])
            pool = app.state.sessions.jobs.pool
            # A transcript alone has no trace. Continuing the conversation records the new turn.
            await pool.execute("DELETE FROM moegal_trace_events WHERE session_id=$1", sid)
            self.assertEqual((await self.client.get(path)).json(), {"items": [], "before": None, "cursor": 0})
            (await self.client.post("/chat", json={"session_id": sid, "message": "再读一次"})).raise_for_status()
            fresh = (await self.client.get(path)).json()["items"]
            self.assertTrue(any(r["kind"] == "model" for r in fresh))
            self.assertNotIn(first["turn"], {r["turn"] for r in fresh})
            (await self.client.delete("/sessions/" + sid)).raise_for_status()
            self.assertEqual(await pool.fetchval("SELECT count(*) FROM moegal_trace_blobs WHERE session_id=$1", sid), 0)

    async def test_upstream_retry_records_both_attempts_and_redacts(self):
        reply = await self.client.post("/chat", json={"message": "重试"})
        reply.raise_for_status()
        path = "/sessions/" + reply.json()["session_id"] + "/trajectory"
        rows = (await self.client.get(path)).json()["items"]
        models = [r for r in rows if r["kind"] == "model" and r["purpose"] == "回复"]
        self.assertEqual([(r["step"], r["request_attempt"], r["status"]) for r in models],
                         [(1, 1, "failed"), (1, 2, "completed")])
        self.assertEqual(models[1]["retry_reason"]["status_code"], 429)
        failed = (await self.client.get(path + "/" + models[0]["id"])).json()
        self.assertEqual(failed["body"]["wire_response"]["error"],
                         {"code": "rate_limit", "message": "try later [已隐藏]"})

    async def test_interrupted_stream_keeps_received_events(self):
        sid = str(uuid4())
        base = "/sessions/" + sid
        path = base + "/trajectory"
        (await self.client.put(base + "/turns/" + str(uuid4()), json={"create_session": True, "message": "部分回复"})).raise_for_status()
        await asyncio.wait_for(self.pending.wait(), 10)
        rows = (await self.client.get(path)).json()["items"]
        model = next(r for r in rows if r["kind"] == "model")
        self.assertEqual(model["status"], "running")
        details = path + "/" + model["id"]
        live = (await self.client.get(details)).json()
        self.assertIn("chunks", live["body"], {k: v for k, v in live.items() if k != "body"})
        self.assertEqual(live["body"]["chunks"][0]["choices"][0]["delta"]["content"], "已收到")
        (await self.client.put(base + "/stops/" + str(uuid4()))).raise_for_status()
        async with asyncio.timeout(15):
            while (done := (await self.client.get(details)).json())["status"] == "running":
                await asyncio.sleep(.08)
        self.assertEqual(done["status"], "interrupted")
        self.assertEqual(done["body"]["chunks"], live["body"]["chunks"])
        delta = (await self.client.get(details, params={"after_chunk": live["chunk_cursor"], "include_input": False})).json()
        self.assertNotIn("chunks", delta["body"])
        self.assertNotIn("input", delta["body"])
        async with asyncio.timeout(3):
            updates = app.state.sessions.traces.events(sid, live["revision"])
            event = await anext(updates)
            await updates.aclose()
        replay = json.loads(next(line[6:] for line in event.splitlines() if line.startswith("data: ")))
        self.assertIn(done["id"], [item["id"] for item in replay["items"] if item["status"] == "interrupted"])
