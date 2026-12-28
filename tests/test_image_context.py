"""多图会话的请求、卸载边界和压缩回归，使用离线上游。"""

import asyncio
import json
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import httpx
import httpx2
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError, UnexpectedModelBehavior
from pydantic_ai.messages import (
    BinaryContent, CompactionPart, ImageUrl, ModelMessage, ModelMessagesTypeAdapter, ModelRequest,
    ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage

from moegal_factory.app import app
from moegal_factory.config import Model
from moegal_factory.harness.compaction import ContextCompaction
from moegal_factory.harness.image_budget import OFFLOAD_KEY, saved_offloads
from moegal_factory.harness.images import ImageContext, image_items, image_reference
from moegal_factory.harness.summary import SUMMARY_FOCUS, safe_cutoff
from moegal_factory.harness.trajectory import wire_image_slots
from moegal_factory.models.catalog import ModelOption
from moegal_factory.workspaces.uploads import UploadScope
from tests.responses import response_reply
from tests.services import sign_in, test_services
from tests.test_images import png


def image(turn: str, source: str | None = None) -> ImageUrl:
    return image_reference("upload", source or str(uuid4()), "image/png", turn=turn)


def request_with_images(refs: list[ImageUrl]) -> ModelRequest:
    return ModelRequest(parts=[UserPromptPart(["图片", *refs])])


def visible(messages: list[ModelMessage]) -> list[str]:
    return [
        value.identifier for m in messages for part in m.parts
        if isinstance(part, (ToolReturnPart, UserPromptPart)) and isinstance(part.content, list)
        for value in part.content if isinstance(value, BinaryContent)
    ]


class ImageBudgetTests(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.uploads = AsyncMock()
        self.uploads.image_bytes.return_value = ("test.png", png())
        self.uploads.missing_images.return_value = set()
        self.images = ImageContext(self.uploads, UploadScope("owner", "session", "s"), "s", True, "current")
        self.choice = ModelOption(id="mock", name="mock", context_window=100000)

    async def test_priorities_replay_and_re_read(self) -> None:
        users = [image("start") for _ in range(3)]
        shots = [image("current") for _ in range(22)]
        messages: list[ModelMessage] = [request_with_images(users)]
        for i, shot in enumerate(shots):
            messages.extend([
                ModelResponse(parts=[ToolCallPart("read_image", {}, tool_call_id=str(i))]),
                ModelRequest(parts=[ToolReturnPart("read_image", [shot], tool_call_id=str(i))]),
            ])
        result = await self.images.project(messages)
        self.assertEqual(visible(result.messages), [ref.identifier for ref in users + shots[7:]])
        self.assertEqual(len(result.delta), 7)
        self.assertEqual([row["call_id"] for row in result.budget["items"]], list(map(str, range(7))))
        response = ModelResponse(parts=[TextPart("下一步")])
        result.annotate(response)
        messages.append(response)
        replay = ModelMessagesTypeAdapter.validate_json(ModelMessagesTypeAdapter.dump_json(messages))
        self.uploads.image_bytes.reset_mock()
        replay.append(ModelRequest(parts=[ToolReturnPart(
            "read_image", [image("current", shots[0].identifier)], tool_call_id="reread",
        )]))
        again = await self.images.project(replay)
        self.assertEqual(again.messages[:-2], result.messages)
        self.assertEqual(visible(again.messages)[-1], shots[0].identifier)
        self.assertEqual(self.uploads.image_bytes.await_count, 19)
        self.assertFalse(again.delta)
        self.uploads.missing_images.return_value = {shots[1].identifier}
        deleted = await self.images.project(replay)
        self.assertEqual(deleted.budget["items"][1]["state"], "deleted")
        self.assertNotIn("read_image", deleted.messages[4].parts[0].content[0])

    async def test_count_bytes_and_protected_group(self) -> None:
        mib = 1024 * 1024
        block = b"x" * mib
        sizes = {}

        async def resolve(ref: ImageUrl) -> tuple[bytes, str, int, int]:
            return sizes[ref.identifier], "image/png", 1, 1

        for count, extra, expected, reasons in (
            (24, 0, 24, []), (24, 1, 15, ["bytes"]), (25, 0, 16, ["count", "bytes"]),
        ):
            refs = [image("previous") for _ in range(count)]
            sizes = {ref.identifier: block for ref in refs}
            sizes[refs[-1].identifier] = block + b"x" * extra
            with patch.object(self.images, "resolve", resolve):
                view = await self.images.project([request_with_images(refs)])
            self.assertEqual(visible(view.messages), [ref.identifier for ref in refs[-expected:]])
            self.assertEqual(view.budget["reasons"], reasons)
            self.assertLessEqual(view.budget["sent_bytes"], 24 * mib)

        users = [image("current") for _ in range(12)]
        shots = [image("current") for _ in range(2)]
        double = block * 2
        sizes = {ref.identifier: double for ref in users + shots}
        with patch.object(self.images, "resolve", resolve):
            view = await self.images.project([
                request_with_images(users), ModelResponse(parts=[ToolCallPart("read_image", {})]),
                ModelRequest(parts=[ToolReturnPart("read_image", shots)]),
            ])
        self.assertEqual(visible(view.messages), [ref.identifier for ref in users])
        self.assertEqual(view.budget["sent_bytes"], 24 * mib)
        self.assertEqual(list(view.delta.values()), ["unsent", "unsent"])
        self.assertIn("未送达", view.messages[-1].parts[0].content[0])

    async def test_legacy_refs_survive_index_shift_without_sharing_ids(self) -> None:
        refs = [replace(image("old"), vendor_metadata={"moegal_turn": "old"}) for _ in range(25)]
        first = await self.images.project([request_with_images(refs)])
        response = ModelResponse(parts=[TextPart("ok")])
        first.annotate(response)
        shifted = [ModelRequest(parts=[UserPromptPart("earlier")]), request_with_images(refs), response]
        replay = await self.images.project(shifted)
        self.assertEqual(visible(replay.messages), visible(first.messages))
        self.assertFalse(replay.delta)
        # 同轮两个无法区分的旧位置只做临时限制，绝不能误伤另一个位置。
        conflict = await self.images.project([request_with_images(refs), request_with_images([refs[0]])])
        self.assertTrue(conflict.budget["items"][0]["temporary"])
        self.assertEqual(visible(conflict.messages)[-1], refs[0].identifier)

    async def test_image_rejection_does_not_change_previous_history(self) -> None:
        refs = [image("old") for _ in range(2)]
        tail = image("current")
        messages = [
            request_with_images(refs), ModelResponse(parts=[TextPart("长答" * 2000)]),
            request_with_images([tail]), ModelResponse(parts=[TextPart("近期回复")]),
        ]
        before = ModelMessagesTypeAdapter.dump_json(messages)
        counts = []

        def summarize(prefix: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            counts.append(len(visible(prefix)))
            if counts[-1]:
                raise ModelHTTPError(400, "mock", {"code": "too_many_images"})
            return ModelResponse(parts=[TextPart("记录要点")])

        context = ContextCompaction(self.choice, "s", images=self.images)
        view = await context.reduce(messages, FunctionModel(summarize), "manual")
        self.assertEqual(counts, [2, 1, 0])
        self.assertEqual(len(saved_offloads(view)), 2)
        self.assertEqual([ref.identifier for _, ref in image_items(view)], [tail.identifier])
        self.assertEqual(before, ModelMessagesTypeAdapter.dump_json(messages))
        self.assertFalse(saved_offloads(messages))
        summary, = [part.content for m in view for part in m.parts if isinstance(part, CompactionPart)]
        for ref in refs:
            self.assertIn(ref.identifier, summary)
        self.assertNotIn(tail.identifier, summary)
        # 重新序列化检查点后二次压缩，摘要模型即使漏写 ID，旧图也能再次找回。
        again = ModelMessagesTypeAdapter.validate_json(ModelMessagesTypeAdapter.dump_json(view))
        again.extend([
            ModelRequest(parts=[UserPromptPart("补充工作")]), ModelResponse(parts=[TextPart("文字。" * 5000)]),
            ModelRequest(parts=[UserPromptPart("当前提问")]), ModelResponse(parts=[TextPart("ok")]),
        ])
        repeated = await context.reduce(
            again, FunctionModel(lambda *_: ModelResponse(parts=[TextPart("较短的交接")])), "manual",
        )
        text, = [part.content for m in repeated for part in m.parts if isinstance(part, CompactionPart)]
        for ref in [*refs, tail]:
            self.assertIn(ref.identifier, text)
        self.assertFalse(list(image_items(repeated)))

    async def test_summary_never_reinstates_offloaded_locations(self) -> None:
        refs = [image("old") for _ in range(25)]
        prompt = request_with_images(refs)
        response = ModelResponse(parts=[TextPart("历史记录" * 1000)])
        (await self.images.project([prompt])).annotate(response)
        tail = image("current")
        messages = [prompt, response, request_with_images([tail]), ModelResponse(parts=[TextPart("ok")])]

        def summarize(prefix: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            self.assertEqual(visible(prefix), [ref.identifier for ref in refs[7:]])
            self.assertEqual(str(prefix).count("已卸载"), 7)
            return ModelResponse(parts=[TextPart("交接")])

        self.uploads.image_bytes.reset_mock()
        context = ContextCompaction(self.choice, "s", images=self.images)
        view = await context.reduce(messages, FunctionModel(summarize), "manual")
        self.assertEqual(visible((await self.images.project(view)).messages), [tail.identifier])
        self.assertEqual(saved_offloads(messages), saved_offloads(view))
        # 摘要和保留区段只下载一次。独立的新请求重新校验尾部原图。
        self.assertEqual(self.uploads.image_bytes.await_count, 20)

    async def test_summary_overflow_clips_then_omits_balanced_history(self) -> None:
        prefix: list[ModelMessage] = []
        for i in range(12):
            prefix.extend([
                ModelRequest(parts=[UserPromptPart(str(i))]),
                ModelResponse(parts=[ToolCallPart("inspect", {}, tool_call_id=str(i))]),
                ModelRequest(parts=[ToolReturnPart("inspect", "log" * 5000, tool_call_id=str(i))]),
                ModelResponse(parts=[TextPart("已检查")]),
            ])
        history = [*prefix, ModelRequest(parts=[UserPromptPart("最新消息")]), ModelResponse(parts=[TextPart("ok")])]
        attempts = []

        def fail(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            calls = [p.tool_call_id for m in messages for p in m.parts if isinstance(p, ToolCallPart)]
            results = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
            self.assertEqual(calls, [p.tool_call_id for p in results])
            attempts.append((len(calls), len(results[0].content)))
            raise ModelHTTPError(400, "mock", {"code": "context_length_exceeded"})

        context = ContextCompaction(self.choice, "s", images=self.images)
        with self.assertRaises(ModelHTTPError):
            await context.reduce(history, FunctionModel(fail), "manual")
        self.assertEqual(len(attempts), 4)
        self.assertLess(attempts[1][1], attempts[0][1])
        self.assertLess(attempts[2][0], attempts[1][0])
        self.assertLess(attempts[3][0], attempts[2][0])
        self.assertEqual(len(prefix[2].parts[0].content), 15000)
        self.assertIsNone(context.stats)
        pending = [*prefix[:3], ModelRequest(parts=[UserPromptPart("还没处理结果")])]
        self.assertEqual(safe_cutoff(pending, 3), 1)

    async def test_no_image_fallback_on_auth_or_billing_failure(self) -> None:
        history = [
            request_with_images([image("old")]), ModelResponse(parts=[TextPart("x" * 6000)]),
            ModelRequest(parts=[UserPromptPart("近期请求")]), ModelResponse(parts=[TextPart("ok")]),
        ]
        for status in (401, 402, 403, 429):
            failed = AsyncMock(side_effect=ModelHTTPError(status, "mock", {"message": "image limit"}))
            cap = ContextCompaction(self.choice, "s", images=self.images)
            with self.assertRaises(ModelHTTPError):
                await cap.reduce(history, FunctionModel(failed), "manual")
            self.assertEqual(failed.await_count, 1)
            self.assertFalse(saved_offloads(history))

    async def test_cancel_after_image_rejection_leaves_summary_uncommitted(self) -> None:
        history = [
            request_with_images([image("old")]), ModelResponse(parts=[TextPart("x" * 6000)]),
            ModelRequest(parts=[UserPromptPart("继续")]), ModelResponse(parts=[TextPart("ok")]),
        ]
        waiting = asyncio.Event()

        async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            if visible(messages):
                raise ModelHTTPError(400, "mock", {"code": "too_many_images"})
            waiting.set()
            await asyncio.Event().wait()
            raise AssertionError("已取消的摘要不能继续")

        cap = ContextCompaction(self.choice, "s", images=self.images)
        pending = asyncio.create_task(cap.reduce(history, FunctionModel(respond), "manual"))
        try:
            await asyncio.wait_for(waiting.wait(), 5)
        finally:
            pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertIsNone(cap.stats)
        self.assertFalse(cap.staged)
        self.assertFalse(saved_offloads(history))
        self.assertEqual(len(visible((await self.images.project(history)).messages)), 1)

    async def test_never_accept_tool_call_or_empty_or_truncated_summary(self) -> None:
        history = [
            ModelRequest(parts=[UserPromptPart("旧任务")]), ModelResponse(parts=[TextPart("x" * 9000)]),
            ModelRequest(parts=[UserPromptPart("最近任务")]), ModelResponse(parts=[TextPart("已完成")]),
        ]
        for invalid in (
            ModelResponse(parts=[ToolCallPart("run_command", {"command": "echo invalid"})]),
            ModelResponse(parts=[TextPart(" ")]),
            ModelResponse(parts=[TextPart("不完整")], finish_reason="length"),
        ):
            cap = ContextCompaction(self.choice, "s", images=self.images)
            with self.assertRaises(UnexpectedModelBehavior):
                await cap.reduce(history, FunctionModel(lambda *_: invalid), "manual")
            self.assertIsNone(cap.stats)
            self.assertFalse(cap.staged)

    async def test_reprice_after_offload_and_no_charge_for_placeholders(self) -> None:
        refs = [image("old") for _ in range(24)]
        prompt = request_with_images(refs)
        prior = ModelResponse(parts=[TextPart("done")], usage=RequestUsage(input_tokens=46000))
        (await self.images.project([prompt])).annotate(prior)
        messages = [prompt, prior, request_with_images([image("current")])]
        cap = ContextCompaction(self.choice.model_copy(update={"context_window": 50000}), "s", images=self.images)
        model = FunctionModel(lambda *_: self.fail("不应按卸载前的旧用量触发压缩"))
        self.assertIs(await cap.reduce(messages, model, "auto"), messages)
        self.assertNotIn(OFFLOAD_KEY, prior.metadata)


CHAT = "deepseek::deepseek-flash"
RESPONSES = "openai::gpt-6.3-astra"


def pixels(request: dict) -> list[str]:
    return [parent[key] for _, _, parent, key in wire_image_slots(request)]


class ImageContextWireTests(IsolatedAsyncioTestCase):
    """由真实 SDK 构造请求和解析响应，文件、会话和轨迹走隔离的业务库。"""

    local = False

    async def asyncSetUp(self) -> None:
        model = Model(
            default_model=CHAT,
            DeepSeek={"base_url": "https://chat.test/v1", "api_key": "test-chat"},
            OpenAI={"base_url": "https://responses.test/v1", "api_key": "test-responses"},
        )
        self.root = Path(self.enterContext(TemporaryDirectory()))
        settings = await self.enterAsyncContext(test_services(self.root, local=self.local, model=model))
        if self.local:
            self.root = settings.native.workspace_root / "projects"
        self.calls: list[dict] = []
        self.tools: list[dict[str, str]] = []
        self.errors: list[str] = []
        self.answer = "完成"
        self.enterContext(patch(
            "moegal_factory.app.create_async_httpx2_client",
            side_effect=lambda: httpx2.AsyncClient(transport=httpx2.MockTransport(self.upstream)),
        ))
        self.enterContext(patch(
            "moegal_factory.app.create_title_agent",
            side_effect=lambda *_: Agent(FunctionModel(lambda *_: ModelResponse(parts=[TextPart("测试")]))),
        ))
        self.stack = await self.enterAsyncContext(AsyncExitStack())
        await self.stack.enter_async_context(app.router.lifespan_context(app))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:5000",
        ))
        self.owner = await sign_in(self.client, self.local)
        self.sid = str(uuid4())
        self.path = "/sessions/" + self.sid
        self.trace = self.path + "/trajectory"

    async def upstream(self, request: httpx2.Request) -> httpx2.Response:
        """按队列返回读图调用或错误，不接触任何真实供应商。"""
        if request.url.path.endswith("/models"):
            models = ["gpt-6.3-astra"] if request.url.host == "responses.test" else ["deepseek-flash", "text"]
            return httpx2.Response(200, json={"object": "list", "data": [
                {"id": name, "object": "model", "owned_by": "offline", "created": 1, "supports_images": name != "text"}
                for name in models
            ]})
        data = json.loads(request.content)
        self.calls.append(data)
        if self.errors and (error := self.errors.pop(0)):
            return httpx2.Response(503 if error == "busy" else 400, json={"error": {"message": error, "code": error}})
        is_summary = SUMMARY_FOCUS in str(data)
        args = self.tools.pop(0) if self.tools and not is_summary else None
        text = "旧图是红色。" if is_summary else self.answer
        if request.url.path.endswith("/responses"):
            return response_reply(data, text, tool="read_image" if args else None, args=args)
        msg = {"content": text} if not args else {"tool_calls": [{
            "id": f"call-{len(self.calls)}", "type": "function",
            "function": {"name": "read_image", "arguments": json.dumps(args)},
        }]}
        base = {"id": str(uuid4()), "model": data["model"], "created": 1}
        choice = {"index": 0, "finish_reason": "tool_calls" if args else "stop"}
        if data.get("stream"):
            if args:
                msg["tool_calls"][0]["index"] = 0
            chunk = {**base, "object": "chat.completion.chunk", "choices": [{**choice, "delta": msg}]}
            return httpx2.Response(
                200, headers={"Content-Type": "text/event-stream"},
                content=("data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n").encode(),
            )
        return httpx2.Response(200, json={
            **base, "object": "chat.completion", "choices": [{**choice, "message": {"role": "assistant", **msg}}],
            "usage": {"prompt_tokens": 200, "completion_tokens": 12, "total_tokens": 212},
        })

    async def turn(self, model: str, **extra: object) -> dict:
        """提交网页轮次并等到快照结束。"""
        url = self.path + "/turns/" + str(uuid4())
        body = {"model": model, "message": "按图片继续", "create_session": not self.calls, **extra}
        (await self.client.put(url, json=body)).raise_for_status()
        return (await self.settled())["turns"][-1]

    async def settled(self) -> dict:
        async with asyncio.timeout(45):
            (await self.client.get(self.path + "/events")).raise_for_status()
        return (await self.client.get(self.path)).raise_for_status().json()

    async def compact(self, model: str) -> str:
        (await self.client.post(self.path + "/compact", json={
            "request_id": str(uuid4()), "model": model,
        })).raise_for_status()
        return (await self.settled())["compaction_status"]

    async def upload(self, name: str, color: str) -> str:
        data = png(color)
        return (await self.client.post(
            "/uploads/drafts", params={"name": name, "size": len(data)}, content=data,
        )).raise_for_status().json()["id"]

    async def frames(self, total: int) -> str:
        project = (await self.client.post("/workspaces", json={"name": "截图"})).raise_for_status().json()["id"]
        await app.state.workspaces.open(self.owner, UUID(project))
        for index in range(total):
            path = f"frame{index}.png"
            (self.root / self.owner / project / path).write_bytes(png(size=(32 + index, 16)))
            self.tools.append({"path": path})
        return project

    async def trace_models(self) -> list[dict]:
        page = (await self.client.get(self.trace, params={"limit": 100})).raise_for_status().json()
        return [r for r in page["items"] if r["kind"] == "model" and r["purpose"] != "自动命名"]

    async def test_tool_frames_keep_prefix_and_restart(self) -> None:
        """一轮连续读图，只有第 25、32 张会改写历史。重启及切换模型不能恢复旧位置。"""
        project = await self.frames(36)
        reply = (await self.client.post("/chat", json={
            "workspace_id": project, "model": CHAT, "message": "读取渲染截图",
        })).raise_for_status().json()
        self.sid = reply["session_id"]
        self.path = "/sessions/" + self.sid
        self.trace = self.path + "/trajectory"
        self.assertEqual(len(self.calls), 37)
        changes = []
        for i, (prior, current) in enumerate(zip(self.calls, self.calls[1:]), start=1):
            self.assertEqual(prior["tools"], current["tools"])
            if current["messages"][:len(prior["messages"])] != prior["messages"]:
                changes.append(i)
        self.assertEqual(changes, [25, 32])
        self.assertEqual([len(pixels(self.calls[i])) for i in [24, 25, 31, 32, 36]], [24, 18, 24, 18, 22])
        models = await self.trace_models()
        self.assertEqual([i for i, t in enumerate(models) if t.get("checkpoint") == "saved"], [25, 32])
        for i in changes:
            details = (await self.client.get(self.trace + "/" + models[i]["id"])).raise_for_status().json()
            budget = details["body"]["image_budget"]
            self.assertEqual((budget["sent_count"], budget["new_count"], budget["reasons"]), (18, 7, ["count"]))
            self.assertEqual(len(details["body"]["wire_images"]), 18)
            self.assertTrue(all(item["call_id"] for item in budget["items"]))
        self.assertNotIn("occurrence_id", str(self.calls))
        store = app.state.sessions.store
        messages = (await store.load(self.sid, scope=self.owner)).messages
        self.assertEqual(len(saved_offloads(messages)), 14)
        self.assertEqual(len(list(image_items(messages))), 36)
        self.assertNotIn(b"data:image", ModelMessagesTypeAdapter.dump_json(messages))
        await self.stack.aclose()
        await self.stack.enter_async_context(app.router.lifespan_context(app))
        self.assertEqual((await self.turn("deepseek::text"))["status"], "completed")
        self.assertFalse(pixels(self.calls[-1]))
        self.assertEqual((await self.turn(RESPONSES))["status"], "completed")
        self.assertEqual(pixels(self.calls[-1]), pixels(self.calls[36]))

    async def test_cross_provider_summary_and_attachment_revocation(self) -> None:
        """跨供应商压缩读取早期原图，近期图片仅在后续请求中出现。"""
        first = await self.upload("red.png", "red")
        self.answer = "旧的处理记录。" * 800
        self.tools = [{"id": first}]
        self.assertEqual((await self.turn(RESPONSES, attachment_ids=[first]))["status"], "completed")
        self.assertIn("opaque-reasoning", str(self.calls[-1]))
        latest = await self.upload("blue.png", "blue")
        self.answer = "完成"
        self.assertEqual((await self.turn(RESPONSES, attachment_ids=[latest]))["status"], "completed")
        self.assertEqual(await self.compact(CHAT), "completed")
        summary = self.calls[-1]
        self.assertEqual(summary["model"], "deepseek-flash")
        self.assertNotIn("opaque-reasoning", str(summary))
        self.assertEqual(pixels(summary), pixels(self.calls[1]))
        self.assertEqual(len(pixels(summary)), 2)
        self.assertNotIn(latest, str(summary))
        event, = [m for m in await self.trace_models() if m["purpose"] == "压缩摘要"]
        detail = self.trace + "/" + event["id"]
        body = (await self.client.get(detail)).raise_for_status().json()["body"]
        self.assertEqual([i["source_id"] for i in body["wire_images"]], [first, first])
        self.assertEqual(body["image_budget"]["sent_count"], 2)
        self.assertEqual((await self.client.get(detail + "/images/0")).status_code, 200)
        self.assertEqual((await self.turn(CHAT))["status"], "completed")
        self.assertEqual(pixels(self.calls[-1]), pixels(self.calls[2])[-1:])
        self.assertIn("旧图是红色", str(self.calls[-1]))
        self.assertIn(first, str(self.calls[-1]))
        (await self.client.delete(self.path + "/uploads/" + first)).raise_for_status()
        self.assertEqual((await self.client.get(detail + "/request.json")).status_code, 409)
        self.assertEqual((await self.client.get(detail + "/images/0")).status_code, 404)
        self.assertEqual((await self.client.get(detail + "/images/1")).status_code, 404)

    async def test_failed_manual_summary_does_not_unload_history(self) -> None:
        first = await self.upload("source.png", "red")
        self.answer = "制作记录。" * 600
        await self.turn(CHAT, attachment_ids=[first])
        self.answer = "完成"
        await self.turn(CHAT)
        self.errors = ["too_many_images", "invalid_request_error"]
        self.assertEqual(await self.compact(RESPONSES), "failed")
        self.assertEqual([len(pixels(c)) for c in self.calls[-2:]], [1, 0])
        self.assertEqual((await self.trace_models())[-1]["checkpoint"], "discarded")
        self.assertEqual((await self.turn(CHAT))["status"], "completed")
        self.assertEqual(pixels(self.calls[-1]), pixels(self.calls[0]))
        self.assertEqual(await self.compact("deepseek::text"), "completed")
        self.assertFalse(pixels(self.calls[-1]))
        self.assertIn(first, str(self.calls[-1]))
        self.assertNotIn("moegal-image://", str(self.calls[-1]))

    async def test_auto_summary_replays_prefix_without_executing_tools(self) -> None:
        """两种协议的自动摘要使用原系统指令、工具序列和旧图，不能把新图送进旧区段。"""
        for model, key in ((CHAT, "messages"), (RESPONSES, "input")):
            with self.subTest(model=model):
                self.calls.clear()
                self.sid = str(uuid4())
                self.path = "/sessions/" + self.sid
                self.trace = self.path + "/trajectory"
                old = await self.upload("old.png", "red")
                latest = await self.upload("latest.png", "blue")
                self.answer = "旧记录" * 2000
                self.assertEqual((await self.turn(model, attachment_ids=[old]))["status"], "completed")
                self.answer = "新结果"
                with patch("moegal_factory.harness.compaction.resolve_context_window", return_value=1000):
                    self.assertEqual((await self.turn(model, attachment_ids=[latest]))["status"], "completed")
                prior, summary, live = self.calls
                self.assertEqual(summary["tools"], prior["tools"])
                self.assertEqual(summary.get("instructions"), prior.get("instructions"))
                self.assertEqual(summary[key][:len(prior[key])], prior[key])
                self.assertEqual(summary["tool_choice"], "none")
                self.assertIn(SUMMARY_FOCUS, str(summary[key][-1]))
                self.assertEqual(pixels(summary), pixels(prior))
                self.assertEqual(len(pixels(live)), 1)
                self.assertNotEqual(pixels(live), pixels(prior))
                self.assertIn(latest, str(live))
                self.assertIn("旧图是红色", str(live))
                self.assertNotIn("旧记录", str(live))

    async def test_transient_failure_after_summary_reuses_selection(self) -> None:
        """正式回复临时失败时不能重复付费生成摘要，也不能回填已卸载的旧图。"""
        old = await self.upload("old.png", "red")
        latest = await self.upload("latest.png", "blue")
        self.answer = "旧记录" * 2000
        await self.turn(CHAT, attachment_ids=[old])
        self.answer = "完成"
        self.errors = ["too_many_images", "", "busy"]
        with patch("moegal_factory.harness.compaction.resolve_context_window", return_value=1000):
            self.assertEqual((await self.turn(CHAT, attachment_ids=[latest]))["status"], "completed")
        self.assertEqual([len(pixels(body)) for body in self.calls], [1, 1, 0, 1, 1])
        self.assertEqual(self.calls[-1], self.calls[-2])
        self.assertEqual(len([r for r in await self.trace_models() if r["purpose"] == "压缩摘要"]), 2)
        self.assertIn(old, str(self.calls[-1]))
        self.assertNotIn("旧记录", str(self.calls[-1]))
        stored = await app.state.sessions.store.load(self.sid, scope=self.owner)
        self.assertEqual(list(saved_offloads(stored.messages).values()), ["provider"])

    async def test_step_recovery_keeps_offloads_isolated_until_reply_commit(self) -> None:
        project = await self.frames(26)
        self.errors = [""] * 26 + ["invalid_request_error"]
        failed = await self.turn(RESPONSES, workspace_id=project)
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(len(pixels(self.calls[-1])), 19)
        store = app.state.sessions.store
        self.assertFalse((await store.load(self.sid, scope=self.owner)).messages)
        row = await app.state.sessions.jobs.pool.fetchrow(
            "SELECT frontier FROM moegal_run_checkpoints WHERE session_id=$1", self.sid,
        )
        self.assertNotIn("data:image", row["frontier"])
        self.assertEqual(len(saved_offloads(ModelMessagesTypeAdapter.validate_json(row["frontier"]))), 7)
        self.assertIn("discarded", [r.get("checkpoint") for r in await self.trace_models()])
        await self.stack.aclose()
        await self.stack.enter_async_context(app.router.lifespan_context(app))
        (await self.client.put(self.path + "/turns/" + failed["id"], json={
            "attempt": 2, "message": failed["user"], "model": RESPONSES,
        })).raise_for_status()
        resumed, = (await self.settled())["turns"]
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(len(self.calls), 28)
        self.assertEqual(pixels(self.calls[-1]), pixels(self.calls[-2]))
        stored = await app.state.sessions.store.load(self.sid, scope=self.owner)
        self.assertEqual(len(saved_offloads(stored.messages)), 7)

    async def test_manual_image_limit_commits_only_with_checkpoint(self) -> None:
        old = await self.upload("red.png", "red")
        self.answer = "旧记录。" * 800
        await self.turn(CHAT, attachment_ids=[old])
        self.answer = "继续"
        await self.turn(CHAT)
        self.errors = ["too_many_images"]
        self.assertEqual(await self.compact(CHAT), "completed")
        self.assertEqual([len(pixels(body)) for body in self.calls[-2:]], [1, 0])
        events = [r for r in await self.trace_models() if r["purpose"] == "压缩摘要"]
        self.assertEqual([r["status"] for r in events], ["failed", "completed"])
        self.assertEqual(events[-1]["checkpoint"], "saved")
        await self.stack.aclose()
        await self.stack.enter_async_context(app.router.lifespan_context(app))
        store = app.state.sessions.store
        cap = await store.compaction(self.sid, app.state.catalog.default_option)
        self.assertEqual(list(saved_offloads(cap.view).values()), ["provider"])
        self.assertFalse(saved_offloads((await store.load(self.sid, scope=self.owner)).messages))
        self.assertEqual((await self.turn(CHAT))["status"], "completed")
        self.assertFalse(pixels(self.calls[-1]))

    async def test_reply_commit_failure_rolls_back_offloads_and_trace(self) -> None:
        first = await self.upload("first.png", "red")
        await self.turn(CHAT, attachment_ids=[first])
        second = await self.upload("second.png", "blue")
        # 小预算只用于触发一次真实的卸载事务，在写入 SDK 历史之后模拟数据库失败。
        with (
            patch("moegal_factory.harness.image_budget.MAX_REQUEST_IMAGES", 1),
            patch("moegal_factory.harness.image_budget.TARGET_IMAGES", 1),
            patch("moegal_factory.chat.store.ChatStore.write_checkpoint", side_effect=RuntimeError("rollback")),
        ):
            failed = await self.turn(CHAT, attachment_ids=[second])
        self.assertEqual(failed["status"], "failed")
        self.assertNotEqual(pixels(self.calls[1]), pixels(self.calls[0]))
        self.assertEqual((await self.trace_models())[-1]["checkpoint"], "discarded")
        stored = await app.state.sessions.store.load(self.sid, scope=self.owner)
        self.assertFalse(saved_offloads(stored.messages))
        self.assertEqual(len(list(image_items(stored.messages))), 1)
        self.assertEqual((await self.turn(CHAT))["status"], "completed")
        self.assertEqual(pixels(self.calls[-1]), pixels(self.calls[0]))
