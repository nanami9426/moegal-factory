"""通过会话 API 验证 OpenAI Responses 的完整请求和轨迹。"""

import asyncio
import json
import unittest
from copy import deepcopy
from unittest.mock import patch
from uuid import uuid4

import httpx
import httpx2
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelRequestRejectedError
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.openai import OpenAIResponsesModel

from moegal_factory.app import app
from moegal_factory.config import Model
from tests.responses import response_reply
from tests.services import test_services
from tests.test_images import png


ASTRA = "gpt-6.3-astra"
SOL = "gpt-6.1-sol"


class ResponsesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        settings = Model(default_model="OpenAI::" + ASTRA,
                         OpenAI={"base_url": "https://openai.test/v1", "api_key": "mock-key"})
        config = await self.enterAsyncContext(test_services(model=settings))
        # 和故障会话一样声明命令及后台工具，测试只会调用上传工具。
        config.sandbox.enabled = True
        self.requests: list[dict] = []
        self.answer = "完成"
        self.tool: tuple[str, dict] | None = None
        self.error: dict | None = None
        self.usage: dict | None = None
        self.enterContext(patch("moegal_factory.app.create_async_httpx2_client", side_effect=lambda:
                               httpx2.AsyncClient(transport=httpx2.MockTransport(self.upstream))))
        self.enterContext(patch("moegal_factory.app.create_title_agent", return_value=Agent(FunctionModel(
            lambda m, info: ModelResponse(parts=[TextPart("测试")])))))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"))
        account = {"username": "Alice", "password": "test-pass"}
        (await self.client.post("/auth/register", json=account)).raise_for_status()

    async def upstream(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"object": "list", "data": [
                {"id": name, "object": "model", "owned_by": "test", "created": 1}
                for name in (ASTRA, SOL, "gpt-5.4")
            ]})
        self.assertEqual(request.url.path, "/v1/responses")
        data = json.loads(request.content)
        self.requests.append(data)
        self.assertIs(data["store"], False)
        self.assertNotIn("previous_response_id", data)
        self.assertNotIn("messages", data)
        if data["model"] != "gpt-5.4":
            self.assertNotEqual(data.get("reasoning", {}).get("effort"), "none")
        if self.tool:
            tool, args = self.tool
            self.tool = None
            return response_reply(data, tool=tool, args=args)
        if self.error and not data.get("stream"):
            return httpx2.Response(400, json={"error": self.error})
        return response_reply(data, self.answer, error=self.error, usage=self.usage)

    async def submit(self, model: str, **extra: object) -> tuple[str, dict]:
        """提交首轮网页请求，等候流结束并读取持久化的会话。

        Args:
            model: OpenAI 的原始模型 ID。
            extra: 覆盖默认提问的提交参数。
        """
        path = "/sessions/" + str(uuid4())
        body = {"create_session": True, "message": "你好", "model": "openai::" + model, **extra}
        (await self.client.put(path + "/turns/" + str(uuid4()), json=body)).raise_for_status()
        async with asyncio.timeout(15):
            (await self.client.get(path + "/events")).raise_for_status()
        return path, (await self.client.get(path)).raise_for_status().json()

    async def trace(self, path: str) -> list[dict]:
        rows = (await self.client.get(path + "/trajectory")).raise_for_status().json()["items"]
        return [r for r in rows if r["purpose"] == "回复" and r["kind"] in ("model", "tool")]

    async def test_effort_on_responses_tool_steps_and_default_followup(self) -> None:
        rejected = await self.client.post("/chat", json={"message": "你好", "reasoning_effort": "none"})
        self.assertEqual(rejected.status_code, 422)
        self.assertEqual(self.requests, [])
        self.tool = ("list_uploads", {})
        path, detail = await self.submit(ASTRA, reasoning_effort="max")
        self.assertEqual(detail["turns"][0]["model"]["reasoning_effort"], "max")
        self.assertEqual([r["reasoning"]["effort"] for r in self.requests], ["max", "max"])
        self.assertNotIn("reasoning_effort", self.requests[0])
        (await self.client.post("/chat", json={"session_id": path.split("/")[-1], "message": "继续"})).raise_for_status()
        self.assertNotIn("effort", self.requests[-1].get("reasoning", {}))
        self.assertIsNone((await self.client.get(path)).json()["turns"][-1]["switched_from"])

    async def test_explicit_disable_on_responses(self) -> None:
        _, detail = await self.submit("gpt-5.4", reasoning_effort="none")
        self.assertEqual(detail["turns"][0]["model"]["reasoning_effort"], "none")
        self.assertEqual(self.requests[-1]["reasoning"]["effort"], "none")
        self.assertNotIn("thinking", self.requests[-1])

    async def test_cache_reads_distinguish_zero_from_missing_after_reload(self) -> None:
        for details, expected in (
            ({"cached_tokens": 0, "cache_write_tokens": 0}, 0),
            ({"cached_tokens": 0, "cache_write_tokens": 1169}, 0),
            ({"cached_tokens": 1169, "cache_write_tokens": 0}, 1169),
            ({}, None),
        ):
            with self.subTest(details=details):
                self.usage = {
                    "input_tokens": 1353, "input_tokens_details": details,
                    "output_tokens": 81, "output_tokens_details": {"reasoning_tokens": 0},
                    "total_tokens": 1434,
                }
                path, detail = await self.submit(ASTRA)
                self.assertEqual(detail["context_usage"]["cache_read_tokens"], expected)
                (await self.client.post("/chat", json={
                    "session_id": detail["session_id"], "message": "继续",
                })).raise_for_status()
                reloaded = (await self.client.get(path)).raise_for_status().json()
                self.assertEqual(reloaded["context_usage"]["cache_read_tokens"], expected)

    async def test_greeting_and_streamed_tool_replay(self) -> None:
        for model in (ASTRA, SOL):
            with self.subTest(model=model):
                path, detail = await self.submit(model)
                self.assertEqual(detail["turns"][0]["assistant"], "完成")
                self.assertEqual(detail["context_usage"]["cache_read_tokens"], 60)
                self.assertEqual(self.requests[-1]["model"], model)
                self.assertCountEqual(
                    [tool["name"] for tool in self.requests[-1]["tools"]],
                    [
                        "list_directory", "read_file", "write_file",
                        "file_info", "read_binary", "manage_file",
                        "list_uploads", "read_upload", "list_images", "read_image", "run_command",
                        "submit_command", "list_tasks", "search_tasks", "get_task_result", "cancel_task",
                    ],
                )
                self.assertIn({"role": "user", "content": "你好"}, self.requests[-1]["input"])
                self.tool = ("list_uploads", {})
                path, detail = await self.submit(model, message="查看附件")
                self.assertEqual(detail["turns"][0]["status"], "completed")
                first, tool, last = await self.trace(path)
                self.assertEqual((first["protocol"], last["protocol"]), ("responses", "responses"))
                self.assertEqual((tool["requested_by"], tool["consumed_by"]), (first["id"], last["id"]))
                self.assertEqual(first["executions"], [{"id": tool["id"], "name": "list_uploads"}])
                self.assertEqual(last["usage"]["cache_read_tokens"], 60)
                reasoning, call, result = self.requests[-1]["input"][-3:]
                self.assertEqual(reasoning["encrypted_content"], "opaque-reasoning")
                self.assertEqual((call["type"], result["type"]), ("function_call", "function_call_output"))
                self.assertEqual((call["call_id"], result["call_id"]), (tool["call_id"], tool["call_id"]))
                for event in (first, last):
                    record = (await self.client.get(path + "/trajectory/" + event["id"])).json()
                    self.assertNotIn("opaque-reasoning", str(record))
                    self.assertEqual(record["body"]["chunks"][-1]["type"], "response.completed")
                follow = await self.client.post("/chat", json={
                    "session_id": path.split("/")[-1], "model": "openai::" + model, "message": "接着说",
                })
                self.assertEqual(follow.raise_for_status().json()["reply"], "完成")
                self.assertIn(reasoning, self.requests[-1]["input"])
                self.assertIn(result, self.requests[-1]["input"])

    async def test_user_and_tool_image_export_and_revocation(self) -> None:
        project = (await self.client.post("/workspaces", json={"name": "图片测试"})).json()["id"]
        uploads = f"/workspaces/{project}/uploads"
        raw = png()
        uid = (await self.client.post(uploads, params={"name": "a.png", "size": len(raw)},
                                      content=raw)).raise_for_status().json()["id"]
        self.tool = ("read_image", {"id": uid})
        response = await self.client.post("/chat", json={
            "message": "查看原图", "workspace_id": project, "attachment_ids": [uid],
        })
        path = "/sessions/" + response.raise_for_status().json()["session_id"]
        first, tool, last = await self.trace(path)
        self.assertEqual((first["image_count"], last["image_count"]), (1, 2))
        self.assertEqual((tool["requested_by"], tool["consumed_by"]), (first["id"], last["id"]))
        url = path + "/trajectory/" + last["id"]
        body = (await self.client.get(url)).json()["body"]
        self.assertNotIn("data:image", str(body))
        self.assertTrue(body["redacted"])
        self.assertEqual([(i["source_id"], i["call_id"]) for i in body["wire_images"]],
                         [(uid, None), (uid, tool["call_id"])])
        self.assertEqual((await self.client.get(url + "/images/1")).content, raw)
        exported = (await self.client.get(url + "/request.json")).raise_for_status().json()
        expected = deepcopy(self.requests[-1])
        self.assertEqual(expected["input"][-1]["output"][-1]["type"], "input_image")
        self.assertEqual(expected["input"][-3].pop("encrypted_content"), "opaque-reasoning")
        self.assertEqual(exported, expected)
        (await self.client.delete(uploads + "/" + uid)).raise_for_status()
        self.assertEqual((await self.client.get(url + "/request.json")).status_code, 409)
        for slot in (0, 1):
            self.assertEqual((await self.client.get(url + f"/images/{slot}")).status_code, 404)

    async def test_retry_after_tool_keeps_reasoning_and_does_not_repeat_tool(self) -> None:
        self.tool = ("list_uploads", {})
        self.error = {"code": "invalid_request_error", "message": "请求参数无效"}
        path, detail = await self.submit(SOL, reasoning_effort="low")
        turn, = detail["turns"]
        self.assertEqual(turn["error"], "model_request_rejected")
        self.assertTrue(turn["resumable"])
        self.assertEqual(len(self.requests), 2)
        before = self.requests[-1]["input"]
        self.assertEqual(self.requests[-1]["reasoning"]["effort"], "low")
        self.error = None
        (await self.client.put(path + "/turns/" + turn["id"], json={
            "model": "openai::" + SOL, "message": turn["user"], "attempt": 2,
            "reasoning_effort": "max",
        })).raise_for_status()
        (await self.client.get(path + "/events")).raise_for_status()
        restored, = (await self.client.get(path)).json()["turns"]
        self.assertEqual((restored["status"], restored["attempt"]), ("completed", 2))
        self.assertEqual(self.requests[-1]["reasoning"]["effort"], "max")
        self.assertEqual(len(self.requests), 3)
        for item in before[-3:]:
            self.assertIn(item, self.requests[-1]["input"])
        self.assertEqual(sum(r["kind"] == "tool" for r in await self.trace(path)), 1)

    async def test_automatic_compaction_uses_responses(self) -> None:
        old = self.answer = "历史答复" * 500
        path, detail = await self.submit(ASTRA)
        self.answer = "摘要"
        # 缩小下一次请求的预算，在已有回复之后触发自动压缩。
        with patch("moegal_factory.harness.compaction.resolve_context_window", return_value=128):
            (await self.client.post("/chat", json={
                "session_id": detail["session_id"], "message": "下一问", "reasoning_effort": "high",
            })).raise_for_status()
        self.assertEqual((await self.client.get(path)).json()["last_compaction"]["trigger"], "auto")
        self.assertNotIn("effort", self.requests[-2].get("reasoning", {}))
        self.assertEqual(self.requests[-1]["reasoning"]["effort"], "high")
        self.assertNotIn(old, str(self.requests[-1]["input"]))
        self.assertIn("摘要", str(self.requests[-1]["input"]))

    async def test_manual_compaction_and_followup_use_responses(self) -> None:
        old = self.answer = "旧的记录" * 500
        path, detail = await self.submit(ASTRA)
        self.answer = "完成"
        follow = {"session_id": detail["session_id"], "message": "继续"}
        (await self.client.post("/chat", json=follow)).raise_for_status()
        (await self.client.post(path + "/compact", json={
            "request_id": str(uuid4()), "model": "openai::" + SOL,
        })).raise_for_status()
        (await self.client.get(path + "/events")).raise_for_status()
        self.assertEqual((await self.client.get(path)).json()["compaction_status"], "completed")
        self.assertEqual(self.requests[-1]["model"], SOL)
        self.assertIn(old, str(self.requests[-1]["input"]))
        rows = (await self.client.get(path + "/trajectory")).json()["items"]
        summary, = [r for r in rows if r["kind"] == "model" and r["purpose"] == "压缩摘要"]
        self.assertEqual(summary["protocol"], "responses")
        (await self.client.post("/chat", json=follow)).raise_for_status()
        self.assertNotIn(old, str(self.requests[-1]["input"]))
        self.assertEqual((await self.client.get(path)).json()["turns"][0]["assistant"], old)

    async def test_rejection_before_http_and_in_stream(self) -> None:
        rejection = ModelRequestRejectedError(
            SOL, "OpenAI rejects tools while reasoning is enabled over Chat Completions. secret-must-not-leak")
        with patch.object(OpenAIResponsesModel, "request_stream", side_effect=rejection):
            path, detail = await self.submit(SOL)
        self.assertEqual(detail["turns"][0]["error"], "model_request_rejected")
        self.assertEqual(self.requests, [])
        event, = await self.trace(path)
        self.assertEqual(event["source"], "SDK")
        self.assertIn("Responses API", event["reason"]["message"])
        self.assertNotIn("secret-must-not-leak", str(event))
        self.error = {"code": "invalid_request_error", "type": "invalid_request_error", "message": "错误 mock-key"}
        reply = await self.client.post("/chat", json={"message": "你好"})
        self.assertEqual(reply.status_code, 422)
        self.assertEqual(reply.json()["detail"]["code"], "model_request_rejected")
        path, detail = await self.submit(ASTRA)
        self.assertEqual(detail["turns"][0]["error"], "model_request_rejected")
        event, = await self.trace(path)
        self.assertEqual(event["http_status"], 200)
        self.assertEqual(event["reason"]["message"], "错误 [已隐藏]")
        body = (await self.client.get(path + "/trajectory/" + event["id"])).json()["body"]
        self.assertNotIn("mock-key", str(body))
        self.assertEqual(body["chunks"][-1]["type"], "response.failed")
        self.assertTrue(any(c["type"] == "response.output_text.delta" for c in body["chunks"]))
        self.assertEqual(len(self.requests), 2)
