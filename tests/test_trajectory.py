import asyncio
import base64
import hashlib
import json
import unittest
from contextlib import AsyncExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import httpx2
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from moegal_factory.app import app
from moegal_factory.harness.trajectory import capture_images
from tests.services import sign_in, test_services


class CaptureTests(unittest.TestCase):
    def test_unmatched_sources_keep_only_wire_metadata(self):
        from tests.test_images import png

        raw = png()
        digest = hashlib.sha256(raw).hexdigest()
        encoded = base64.b64encode(raw).decode("ascii")
        content = [{"type": "text", "text": "附件 ID pretend-id"}] + [
            {"type": "image_url", "image_url": {"url": url}} for url in
            ("data:image/png;base64," + encoded, "data:image/png;base64,bad?", "https://example.com/picture.png")]
        images, assets, count = capture_images({"messages": [{"role": "user", "content": content}]},
                                               [("real-id", digest, None)])
        self.assertEqual(count, 3)
        self.assertEqual(images[0]["sha256"], digest)
        self.assertNotIn("source_id", images[0])
        self.assertNotIn("sha256", images[1])
        self.assertEqual(assets, {})
        self.assertNotIn(encoded, str(content))


class TrajectoryTests(unittest.IsolatedAsyncioTestCase):
    local = False

    async def asyncSetUp(self):
        self.files_root = Path(self.enterContext(TemporaryDirectory()))
        settings = await self.enterAsyncContext(test_services(self.files_root, local=self.local))
        if self.local:
            self.files_root = settings.native.workspace_root / "projects"
        self.image_args = None
        self.failure_response = None
        self.bodies = []
        self.pending = asyncio.Event()
        self.release = asyncio.Event()
        self.enterContext(patch("moegal_factory.app.create_async_httpx2_client",
                                side_effect=lambda: httpx2.AsyncClient(transport=httpx2.MockTransport(self.upstream))))
        # Local fake provider; never contact a real upstream.
        self.enterContext(patch("moegal_factory.app.create_title_agent", return_value=Agent(FunctionModel(
            lambda m, info: ModelResponse(parts=[TextPart("测试")])))))
        self.server = await self.enterAsyncContext(AsyncExitStack())
        await self.server.enter_async_context(app.router.lifespan_context(app))
        self.client, self.other = [await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:5000")) for _ in range(2)]
        self.owner = await sign_in(self.client, self.local, "Alice")
        if not self.local:
            await sign_in(self.other, False, "Bob")

    async def upstream(self, request):
        data = json.loads(request.content)
        self.bodies.append(data)
        if self.failure_response:
            return self.failure_response()
        base = {"model": data["model"], "created": 1, "id": "answer"}
        if (len(self.bodies) == 1 and any(m.get("role") == "user" and m.get("content") == "重试 test-service"
                                          for m in data["messages"])):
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
        if self.image_args and not any(m.get("role") == "tool" for m in data["messages"]):
            msg = {"role": "assistant", "tool_calls": [{"id": "read-image", "type": "function", "function": {
                "name": "read_image", "arguments": json.dumps(self.image_args)}}]}
        elif (data["messages"][-1] == {"role": "user", "content": "读取文件"}
              and any(t.get("function", {}).get("name") == "read_file" for t in data.get("tools", []))):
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
        self.assertEqual(first["protocol"], "chat_completions")
        self.assertEqual(first["executions"], [{"id": tool["id"], "name": "read_file"}])
        self.assertEqual(tool["requested_by"], first["id"])
        self.assertEqual(tool["consumed_by"], second["id"])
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
            self.assertEqual((await self.other.get(route)).status_code, 401 if self.local else 404)
        tail = (await self.client.get(path, params={"limit": 1})).json()
        prev = (await self.client.get(path, params={"before": tail["before"]})).json()
        self.assertNotIn(tail["items"][0]["id"], [r["id"] for r in prev["items"]])
        await self.server.aclose()
        async with app.router.lifespan_context(app):
            self.assertEqual((await self.client.get(path + "/" + second["id"])).json()["body"], second["body"])
            pool = app.state.sessions.jobs.pool
            # 旧记录只有 SDK 输出和 HTTP 消息。按已记录的调用 ID 恢复跳转。
            if self.local:
                await pool.execute("""UPDATE moegal_trace_events SET header=json_remove(header,
                    '$.links_version','$.wire_version','$.executions','$.requested_by','$.consumed_by','$.output_calls')
                    WHERE session_id=$1""", sid)
            else:
                await pool.execute("""UPDATE moegal_trace_events SET header=header -
                    ARRAY['links_version','wire_version','executions','requested_by','consumed_by','output_calls']::text[]
                    WHERE session_id=$1""", sid)
            for event, expected in ((first, {"executions": first["executions"]}),
                                    (tool, {"requested_by": first["id"], "consumed_by": second["id"]})):
                legacy = (await self.client.get(path + "/" + event["id"])).raise_for_status().json()
                self.assertEqual(legacy["body"]["links"], expected)
            self.assertEqual((await self.client.get(path + "/" + second["id"] + "/request.json")).status_code, 409)
            # A transcript alone has no trace. Continuing the conversation records the new turn.
            await pool.execute("DELETE FROM moegal_trace_events WHERE session_id=$1", sid)
            self.assertEqual((await self.client.get(path)).json(), {"items": [], "before": None, "cursor": 0})
            (await self.client.post("/chat", json={"session_id": sid, "message": "再读一次"})).raise_for_status()
            fresh = (await self.client.get(path)).json()["items"]
            self.assertTrue(any(r["kind"] == "model" for r in fresh))
            self.assertNotIn(first["turn"], {r["turn"] for r in fresh})
            (await self.client.delete("/sessions/" + sid)).raise_for_status()
            self.assertEqual(await pool.fetchval("SELECT count(*) FROM moegal_trace_blobs WHERE session_id=$1", sid), 0)

    async def test_image_export_tracks_exact_bytes_and_revokes_by_attachment(self):
        from filesystem_service.images import normalize_image
        from tests.test_images import png

        self.release.set()
        project = (await self.client.post("/workspaces", json={"name": "图片轨迹"})).json()["id"]
        upload_path = f"/workspaces/{project}/uploads"
        raw = png("red", (3000, 1500))
        normalized, _, width, height = normalize_image(raw)
        self.assertNotEqual(normalized, raw)
        ids = [(await self.client.post(upload_path, params={"name": name, "size": len(raw)},
                                       content=raw)).raise_for_status().json()["id"] for name in ("a.png", "b.png")]
        response = await self.client.post("/chat", json={"message": "比较图片", "workspace_id": project, "attachment_ids": ids})
        session = response.raise_for_status().json()["session_id"]
        trace = "/sessions/" + session + "/trajectory"
        model = next(r for r in (await self.client.get(trace)).json()["items"]
                     if r["kind"] == "model" and r["purpose"] == "回复")
        path = trace + "/" + model["id"]
        self.assertEqual(model["image_count"], 2)
        self.assertIn((await self.client.get(path + "/request.json")).raise_for_status().json(), self.bodies)
        detail = (await self.client.get(path)).json()["body"]
        self.assertEqual([i["source_id"] for i in detail["wire_images"]], ids)
        self.assertEqual([(i["width"], i["height"]) for i in detail["wire_images"]], [(width, height)] * 2)
        self.assertNotIn("data:image/", json.dumps(detail))
        pool = app.state.sessions.jobs.pool
        self.assertEqual(await pool.fetchval("SELECT count(*) FROM moegal_trace_images WHERE session_id=$1", session), 1)
        self.assertEqual((await self.client.get(path + "/images/0")).content, normalized)
        for suffix in ("/images/0", "/request.json"):
            self.assertEqual((await self.other.get(path + suffix)).status_code, 401 if self.local else 404)

        # 另一个项目聊天先只有文字，模型主动读同一份上传，第二次请求才有像素。
        self.image_args = {"id": ids[0]}
        response = await self.client.post("/chat", json={"message": "读取项目图片", "workspace_id": project})
        other_trace = "/sessions/" + response.raise_for_status().json()["session_id"] + "/trajectory"
        calls = [r for r in (await self.client.get(other_trace)).json()["items"] if r["kind"] == "model" and r["purpose"] == "回复"]
        self.assertEqual([c["image_count"] for c in calls], [0, 1])
        tool_path = other_trace + "/" + calls[1]["id"]
        tool_image, = (await self.client.get(tool_path)).json()["body"]["wire_images"]
        self.assertEqual((tool_image["source_id"], tool_image["call_id"]), (ids[0], "read-image"))
        self.assertIn((await self.client.get(tool_path + "/request.json")).raise_for_status().json(), self.bodies)
        (await self.client.delete(upload_path + "/" + ids[0])).raise_for_status()
        for event_path in (path, tool_path):
            self.assertEqual((await self.client.get(event_path + "/images/0")).status_code, 404)
            self.assertEqual((await self.client.get(event_path + "/request.json")).status_code, 409)
            self.assertEqual((await self.client.get(event_path)).json()["body"]["wire_images"][0]["state"], "deleted")
        self.assertEqual((await self.client.get(path + "/images/1")).content, normalized)
        (await self.client.delete(upload_path + "/" + ids[1])).raise_for_status()
        self.assertEqual(await pool.fetchval("SELECT count(*) FROM moegal_trace_images"), 0)

    async def test_snapshot_trace_survives_overwrite_and_revokes_with_snapshot(self):
        from tests.test_images import png

        project = (await self.client.post("/workspaces", json={"name": "渲染快照"})).raise_for_status().json()["id"]
        await app.state.workspaces.open(self.owner, UUID(project))
        target = self.files_root / self.owner / project / "render.png"
        raw = png("red")
        target.write_bytes(raw)
        self.image_args = {"path": "render.png"}
        reply = (await self.client.post("/chat", json={"message": "解释渲染结果", "workspace_id": project})).raise_for_status()
        sid = reply.json()["session_id"]
        trace = "/sessions/" + sid + "/trajectory"
        model = next(r for r in (await self.client.get(trace)).json()["items"] if r.get("image_count") == 1)
        path = trace + "/" + model["id"]
        image, = (await self.client.get(path)).json()["body"]["wire_images"]
        target.write_bytes(png("blue"))
        self.assertEqual((await self.client.get(path + "/images/0")).raise_for_status().content, raw)
        self.assertIn((await self.client.get(path + "/request.json")).raise_for_status().json(), self.bodies)
        pool = app.state.sessions.jobs.pool
        await pool.execute("DELETE FROM moegal_image_snapshots WHERE session_id=$1 AND id=$2", sid, image["source_id"])
        self.assertEqual((await self.client.get(path + "/images/0")).status_code, 404)
        self.assertEqual((await self.client.get(path + "/request.json")).status_code, 409)

    async def test_upstream_retry_records_both_attempts_and_redacts(self):
        reply = await self.client.post("/chat", json={"message": "重试 test-service"})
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
        for model in models:
            detail_path = path + "/" + model["id"]
            self.assertTrue((await self.client.get(detail_path)).json()["body"]["redacted"])
            exported = (await self.client.get(detail_path + "/request.json")).raise_for_status().json()
            self.assertIn({"role": "user", "content": "重试 [已隐藏]"}, exported["messages"])

    async def assert_quota_failure(
        self, code: str | None, status: int, message: str, *, wire_status: int | None = None,
    ) -> dict:
        """核对模拟欠费后的轮次、轨迹和脱敏结果。"""
        sid = str(uuid4())
        base = "/sessions/" + sid
        tid = str(uuid4())
        (await self.client.put(base + "/turns/" + tid, json={"create_session": True, "message": "你好"})).raise_for_status()
        async with asyncio.timeout(20):
            while True:
                turn, = (await self.client.get(base)).raise_for_status().json()["turns"]
                if turn["status"] == "failed":
                    break
                await asyncio.sleep(.05)
        self.assertEqual(turn["error"], "upstream_quota_exceeded")
        self.assertTrue(turn["resumable"])
        path = base + "/trajectory"
        models = [r for r in (await self.client.get(path)).raise_for_status().json()["items"] if r["kind"] == "model"]
        model, = models
        self.assertEqual(len(self.bodies), 1)
        self.assertEqual(model["status"], "failed")
        self.assertEqual(model["http_status"], status if wire_status is None else wire_status)
        self.assertEqual(model["reason"].get("code"), code)
        self.assertEqual(model["reason"]["message"], message)
        self.assertEqual(model["reason"]["status_code"], status)
        detail = (await self.client.get(path + "/" + model["id"])).raise_for_status().json()
        self.assertEqual(detail["body"]["error"]["message"], message)
        self.assertNotIn("test-secret", str(detail))
        self.assertNotIn("test-service", str(detail))
        self.assertNotIn("opaque-signature", str(detail))
        return detail["body"]

    async def test_quota_http_error_is_visible_without_retry(self):
        self.failure_response = lambda: httpx2.Response(429, json={"error": {
            "code": "insufficient_quota", "type": "insufficient_quota",
            "message": "余额不足 test-service test-secret", "signature": "opaque-signature"}})
        body = await self.assert_quota_failure("insufficient_quota", 429, "余额不足 [已隐藏] [已隐藏]")
        self.assertEqual(body["wire_response"]["error"]["message"], "余额不足 [已隐藏] [已隐藏]")

    async def test_quota_plain_text_http_error_retains_body(self):
        self.failure_response = lambda: httpx2.Response(402, text="Insufficient balance test-secret")
        body = await self.assert_quota_failure(None, 402, "Insufficient balance [已隐藏]")
        self.assertEqual(body["wire_response"]["message"], "Insufficient balance [已隐藏]")

    async def test_quota_error_inside_stream_retains_event_and_reason(self):
        event = {"error": {"code": "insufficient_quota", "type": "insufficient_quota",
                           "message": "余额不足 test-secret", "signature": "opaque-signature"}}
        partial = {"model": "deepseek-flash", "created": 1, "id": "answer", "object": "chat.completion.chunk",
                   "choices": [{"index": 0, "delta": {"content": "已收到"}, "finish_reason": None}]}
        self.failure_response = lambda: httpx2.Response(200, headers={"Content-Type": "text/event-stream"},
            content="".join("data: " + json.dumps(data) + "\n\n" for data in (partial, event)).encode())
        body = await self.assert_quota_failure("insufficient_quota", 429, "余额不足 [已隐藏]", wire_status=200)
        self.assertEqual(body["chunks"][0]["choices"][0]["delta"]["content"], "已收到")
        self.assertEqual(body["chunks"][1]["error"]["message"], "余额不足 [已隐藏]")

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
