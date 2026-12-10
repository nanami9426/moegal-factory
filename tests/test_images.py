"""图片输入的离线模型、附件识别与预算测试。"""

import base64
import json
from contextlib import asynccontextmanager
from io import BytesIO
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
from PIL import Image
from pydantic_ai import Agent, Conversation
from pydantic_ai.messages import BinaryContent, ModelMessagesTypeAdapter, ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.deepseek import DeepSeekProvider

from filesystem_service.contracts import WorkspaceError
from filesystem_service.images import inspect_image, normalize_image
from moegal_factory.harness.images import ImageContext, image_items, image_reference
from moegal_factory.harness.compaction import ContextCompaction
from moegal_factory.harness.run import ChatRun
from moegal_factory.harness.tools import prepare_tools
from moegal_factory.harness.trajectory import clean
from moegal_factory.models.catalog import ModelOption
from moegal_factory.workspaces.uploads import UploadRef, UploadScope, numbered_images


def png(color: str = "red", size: tuple[int, int] = (32, 16)) -> bytes:
    image = Image.new("RGB", size, color)
    buffer = BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


class ImageFormatTests(TestCase):
    def test_detection_and_normalizing(self):
        raw = png(size=(3000, 1500))
        self.assertEqual(inspect_image(raw), {"media_type": "image/png", "width": 3000, "height": 1500})
        self.assertEqual(inspect_image(b"generic"), {})
        self.assertIn("image_error", inspect_image(raw[:20]))
        data, mime, w, h = normalize_image(raw)
        self.assertEqual((mime, w, h), ("image/png", 2048, 1024))
        self.assertEqual(normalize_image(raw), (data, mime, w, h))
        self.assertEqual(normalize_image(png())[0], png())

    def test_supported_formats_and_gif_first_frame(self):
        for format_name, expected in (("JPEG", "image/jpeg"), ("WEBP", "image/webp"), ("GIF", "image/gif")):
            with self.subTest(format=format_name):
                buffer = BytesIO()
                image = Image.new("RGB", (20, 10), "red")
                if format_name == "GIF":
                    image.save(buffer, format_name, save_all=True, append_images=[Image.new("RGB", (20, 10), "blue")], duration=100)
                else:
                    image.save(buffer, format_name)
                raw = buffer.getvalue()
                self.assertEqual(inspect_image(raw), {"media_type": expected, "width": 20, "height": 10})
                data, mime, width, height = normalize_image(raw)
                self.assertEqual((width, height), (20, 10))
                if format_name == "GIF":
                    self.assertEqual(mime, "image/png")
                    with Image.open(BytesIO(data)) as frame:
                        self.assertEqual(frame.convert("RGB").getpixel((0, 0)), (255, 0, 0))

    def test_numbering_and_capability(self):
        refs = [UploadRef(id=str(uuid4()), name=name, size=20, **info)
                for name, info in [("a.png", inspect_image(png())), ("notes.md", {}), ("b.png", inspect_image(png()))]]
        self.assertEqual([item.image_index for item in numbered_images(refs, True)], [1, None, 2])
        with self.assertRaises(WorkspaceError):
            numbered_images(refs, False)
        with self.assertRaises(WorkspaceError):
            numbered_images([refs[0]] * 13, True)


class ModelImageTests(IsolatedAsyncioTestCase):
    async def test_compaction_carries_current_image_references(self):
        old = image_reference("upload", str(uuid4()), "image/png")
        latest = image_reference("upload", str(uuid4()), "image/png")
        history = [
            ModelRequest(parts=[UserPromptPart(["图1 旧图", old])]),
            ModelResponse(parts=[TextPart("旧说明" * 4000)]),
            ModelRequest(parts=[UserPromptPart("请观察新图"), UserPromptPart(["图1 新图", latest])]),
            ModelResponse(parts=[TextPart("新图是蓝色")]),
        ]
        summaries = []

        def summarize(messages, info):
            summaries.append(messages)
            return ModelResponse(parts=[TextPart("旧图的说明已总结，新图仍需保留。")])

        choice = ModelOption(id="deepseek-flash", name="Flash", context_window=8192)
        context = ContextCompaction(choice, "test")
        reduced = await context.reduce(history, FunctionModel(summarize), "manual", transcript=history)
        self.assertTrue(summaries)
        self.assertIn(latest, [ref for _, ref in image_items(reduced)])
        self.assertNotIn(old, [ref for _, ref in image_items(reduced)])
        self.assertIn(old, [ref for _, ref in image_items(history)])
        self.assertLess(context.stats.after_tokens, context.stats.before_tokens)

    async def test_wire_labels_pixels_and_reference_only_history(self):
        red, blue = png("red"), png("blue")
        first, second = str(uuid4()), str(uuid4())
        refs = numbered_images([
            UploadRef(id=first, name="ref.png", size=len(red), **inspect_image(red)),
            UploadRef(id=str(uuid4()), name="brief.txt", size=5),
            UploadRef(id=second, name="result.png", size=len(blue), **inspect_image(blue)),
        ], True)
        uploads = AsyncMock()
        uploads.image_bytes.side_effect = lambda scope, item: ("x.png", {first: red, second: blue}[str(item)])
        scope = UploadScope("owner", "session", str(uuid4()))
        images = ImageContext(uploads, scope, scope.key, True)
        requests = []

        async def upstream(request):
            payload = json.loads(request.content)
            requests.append(payload)
            return httpx.Response(200, json={
                "id": "response", "object": "chat.completion", "created": 1, "model": payload["model"],
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "收到"}}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 2, "total_tokens": 1002},
            })

        @asynccontextmanager
        async def tools():
            yield []

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            model = OpenAIChatModel("deepseek-flash", provider=DeepSeekProvider(api_key="mock", http_client=client))
            agent = Agent(model)
            run = ChatRun(agent, "owner", scope.key, model, ModelOption(id="deepseek-flash", name="Flash"),
                          None, tools(), attachments=tuple(refs), images=images)
            result = await run.reply("比较图一与图二", Conversation())
            blocks = [block for m in requests[-1]["messages"] if isinstance(m.get("content"), list)
                      for block in m["content"]]
            pixels = [base64.b64decode(block["image_url"]["url"].split(",", 1)[1])
                      for block in blocks if block["type"] == "image_url"]
            self.assertEqual(pixels, [red, blue])
            labels = [block["text"] for block in blocks if block["type"] == "text"]
            self.assertTrue(any("图1" in label and first in label for label in labels))
            self.assertTrue(any("图2" in label and second in label for label in labels))
            stored = ModelMessagesTypeAdapter.dump_json(result.conversation.messages)
            self.assertIn(b"moegal-image://upload/", stored)
            self.assertNotIn(base64.b64encode(red), stored)
            self.assertNotIn(b"data:image", json.dumps(clean(requests[-1])).encode())

            again = ModelMessagesTypeAdapter.validate_json(stored)
            uploads.image_bytes.side_effect = WorkspaceError(404, "deleted")
            run = ChatRun(agent, "owner", scope.key, model, ModelOption(id="deepseek-flash", name="Flash"),
                          None, tools(), images=images)
            await run.reply("再看图一", Conversation(messages=again))
            self.assertNotIn("data:image", json.dumps(requests[-1]))
            self.assertIn("已删除", json.dumps(requests[-1], ensure_ascii=False))

    async def test_budget_and_text_only_projection(self):
        data = png()
        uploads = AsyncMock()
        uploads.image_bytes.return_value = ("image.png", data)
        scope = UploadScope("owner", "session", str(uuid4()))
        current = str(uuid4())
        refs = [image_reference("upload", str(uuid4()), "image/png") for _ in range(25)]
        refs.append(image_reference("upload", str(uuid4()), "image/png", turn=current))
        messages = [ModelRequest(parts=[UserPromptPart(refs)])]
        from pydantic_ai.models import ModelRequestContext, ModelRequestParameters
        ctx = ModelRequestContext(model=Agent("test").model, messages=messages, model_settings=None,
                                  model_request_parameters=ModelRequestParameters())
        cap = ImageContext(uploads, scope, scope.key, True, current)
        projected = await cap.prepare_model_request(None, ctx)
        items = projected.messages[0].parts[0].content
        self.assertEqual(sum(isinstance(item, BinaryContent) for item in items), 24)
        self.assertIsInstance(items[-1], BinaryContent)
        self.assertEqual(len(list(image_items(messages))), 26)
        cap.supports_images = False
        uploads.image_bytes.reset_mock()
        projected = await cap.prepare_model_request(None, ctx)
        self.assertTrue(all(isinstance(item, str) for item in projected.messages[0].parts[0].content))
        uploads.image_bytes.assert_not_called()

    async def test_tool_result_is_visual_but_history_stores_reference(self):
        data = png("green")
        item = str(uuid4())
        uploads = AsyncMock()
        uploads.image_bytes.return_value = ("render.png", data)
        scope = UploadScope("owner", "session", str(uuid4()))
        images = ImageContext(uploads, scope, scope.key, True)
        seen = []

        def model(messages, info):
            if not seen:
                seen.append("called")
                self.assertIn("read_image", {tool.name for tool in info.function_tools})
                return ModelResponse(parts=[ToolCallPart("read_image", {"id": item})])
            files = [value for request in messages if isinstance(request, ModelRequest)
                     for part in request.parts if isinstance(part, (ToolReturnPart, UserPromptPart))
                     and isinstance(part.content, (list, tuple)) for value in part.content
                     if isinstance(value, BinaryContent)]
            self.assertEqual([value.data for value in files], [data])
            return ModelResponse(parts=[TextPart("绿色")])

        agent = Agent(FunctionModel(model))
        run = ChatRun(agent, scope.owner, scope.key, None, ModelOption(id="deepseek-flash", name="Flash"),
                      None, prepare_tools(files=None, sandbox=None, owner=scope.owner, executions=[],
                                          session_id=scope.key, images=images), images=images)
        result = await run.reply("读图片", Conversation())
        self.assertEqual(result.output, "绿色")
        saved = ModelMessagesTypeAdapter.dump_json(result.conversation.messages)
        self.assertIn(item.encode(), saved)
        self.assertIn(b"moegal-image://upload/", saved)
        self.assertNotIn(base64.b64encode(data), saved)
