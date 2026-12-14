"""独立联网接口、模型工具和会话历史的离线验证。"""

import asyncio
import json
import unittest
from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import httpx2
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from moegal_factory.app import app
from moegal_factory.config import Model
from moegal_factory.harness.tools import prepare_tools
from moegal_factory.harness.web import DeepSeekWeb, open_web
from moegal_factory.harness.web.client import API_ROOT
from tests.responses import response_reply
from tests.services import test_services

PAGE = "https://example.com/docs"
SECRET = "only-for-deepseek"
ANSWER = f"请参阅[官方文档]({PAGE})。"


class WebClientTests(unittest.IsolatedAsyncioTestCase):
    async def client(
        self,
        handler: Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]],
    ) -> DeepSeekWeb:
        http = await self.enterAsyncContext(httpx.AsyncClient(base_url=API_ROOT, transport=httpx.MockTransport(handler)))
        return DeepSeekWeb(http)

    async def test_official_route_only(self) -> None:
        async with open_web(Model()) as web:
            self.assertIsNone(web)
        for name, root, key, enabled in [
            ("DeepSeek", "https://api.deepseek.com/", SECRET, True),
            ("DEEPSEEK", "https://api.deepseek.com/v1", SECRET, True),
            ("DeepSeek", "https://api.deepseek.com", "", False),
            ("DeepSeek", "http://api.deepseek.com", SECRET, False),
            ("DeepSeek", "https://api.deepseek.com.other.test", SECRET, False),
            ("DeepSeek", "https://api.deepseek.com:8443", SECRET, False),
            ("Other", "https://api.deepseek.com", SECRET, False),
        ]:
            with self.subTest(name=name, root=root, enabled=enabled):
                config = Model(default_model=f"{name}::test", **{name: {"base_url": root, "api_key": key}})
                async with open_web(config) as web:
                    async with prepare_tools(files=None, sandbox=None, owner="user", executions=[], web=web) as tools:
                        names = {name for group in tools for name in group.tools}
                        self.assertEqual(names, {"web_search", "web_fetch"} if enabled else set())

    async def test_parallel_merge_and_partial_error(self) -> None:
        ready = asyncio.Event()
        queries = []

        async def search(request: httpx.Request) -> httpx.Response:
            query = json.loads(request.content)["query"]
            queries.append(query)
            if query == "first":
                await asyncio.wait_for(ready.wait(), 2)
            if query == "bad":
                return httpx.Response(401, text=SECRET)
            if query == "second":
                ready.set()
            hits = [{"url": "javascript:alert(1)"}, {"url": PAGE, "snippet": "摘要"}]
            hits.extend({"url": f"{PAGE}/{query}/{i}", "summary": "字" * 801} for i in range(9))
            return httpx.Response(200, json={"results": hits})

        web = await self.client(search)
        result = await web.search(["first", "bad", "second"])
        self.assertCountEqual(queries, ["first", "bad", "second"])
        self.assertEqual(len(result.results), 10)
        self.assertEqual([h.url for h in result.results[:3]], [PAGE, PAGE + "/first/0", PAGE + "/second/0"])
        self.assertEqual(result.results[0].summary, "摘要")
        self.assertEqual(len(result.results[1].summary), 800)
        self.assertIn("401", result.warnings[0])
        self.assertNotIn(SECRET, result.model_dump_json())
        self.assertIsNone(result.error)

    async def test_empty_invalid_and_truncated(self) -> None:
        web = await self.client(lambda _: httpx.Response(200, json={"results": []}))
        empty = await web.search(["empty"])
        self.assertEqual(empty.results, [])
        self.assertIsNone(empty.error)
        self.assertIsNotNone((await web.fetch(PAGE)).error)
        web = await self.client(lambda _: httpx.Response(200, content=b"not JSON"))
        self.assertIsNotNone((await web.search(["malformed"])).error)
        web = await self.client(lambda _: httpx.Response(200, json={"content": "页" * 30001}))
        page = await web.fetch(PAGE)
        self.assertEqual(len(page.content), 30000)
        self.assertTrue(page.truncated)
        web = await self.client(lambda _: self.fail("无效 URL 不应发起请求"))
        for url in ["", "file:///tmp/x", "https://name:password@site.test", "http://", "https://[broken", "a" * 8193]:
            with self.subTest(url=url[:30]):
                result = await web.fetch(url)
                self.assertTrue(result.error)
                self.assertEqual(result.url, "")

    async def test_retry_after_and_success(self) -> None:
        responses = iter([
            httpx.Response(429, headers={"Retry-After": "3"}),
            httpx.Response(503),
            httpx.Response(200, json={"content": "读取成功"}),
        ])
        web = await self.client(lambda _: next(responses))
        with patch("asyncio.sleep", new_callable=AsyncMock) as delay:
            result = await web.fetch(PAGE)
        self.assertEqual(result.content, "读取成功")
        self.assertEqual([call.args for call in delay.await_args_list], [(3,), (2,)])

    async def test_no_redirect_and_no_error_body_leak(self) -> None:
        async def redirect(request: httpx.Request) -> httpx.Response:
            self.assertEqual(str(request.url), API_ROOT + "search")
            return httpx.Response(307, headers={"Location": PAGE}, text=SECRET)

        model = Model(default_model="DeepSeek::demo", DeepSeek={"base_url": "https://api.deepseek.com", "api_key": SECRET})
        with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", httpx.MockTransport(redirect).handle_async_request):
            async with open_web(model) as web:
                result = await web.search(["hello"])
        self.assertIn("307", result.error)
        self.assertNotIn(SECRET, result.model_dump_json())

    async def test_limited_retries_and_cancellation(self) -> None:
        for status in [400, 401, 402, 403, 404, 408, 429, 500, 503]:
            with self.subTest(status=status), patch("asyncio.sleep", new_callable=AsyncMock) as delay:
                web = await self.client(lambda _: httpx.Response(status, text=SECRET))
                result = await web.fetch(PAGE)
                self.assertIn(str(status), result.error)
                self.assertNotIn(SECRET, result.error)
                self.assertEqual(delay.await_count, 2 if status in (408, 429, 500, 503) else 0)
        started = asyncio.Event()

        async def stall(_: httpx.Request) -> httpx.Response:
            started.set()
            await asyncio.Future()

        web = await self.client(stall)
        with patch("moegal_factory.harness.web.client.TIMEOUT_SECONDS", 0.02):
            self.assertIn("超时", (await web.fetch(PAGE)).error)
        started.clear()
        task = asyncio.create_task(web.search(["slow"]))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task


class WebChatTests(unittest.IsolatedAsyncioTestCase):
    """模拟两个独立上游，验证真实 SDK 和会话存储，不向公网发送请求。"""

    async def asyncSetUp(self) -> None:
        model = Model(
            default_model="DeepSeek::demo",
            DeepSeek={"base_url": "https://api.deepseek.com", "api_key": SECRET},
            Other={"base_url": "https://other.test/v1", "api_key": "other-key"},
            OpenAI={"base_url": "https://openai.test/v1", "api_key": "openai-key"},
        )
        self.web_calls: list[dict] = []
        self.paused = False
        self.fail_answer = False
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        await self.enterAsyncContext(test_services(model=model))
        self.enterContext(patch.object(
            httpx.AsyncHTTPTransport, "handle_async_request", httpx.MockTransport(self.web).handle_async_request,
        ))
        self.enterContext(patch(
            "moegal_factory.app.create_async_httpx2_client",
            side_effect=lambda: httpx2.AsyncClient(transport=httpx2.MockTransport(self.upstream)),
        ))
        title = Agent(FunctionModel(lambda m, info: ModelResponse(parts=[TextPart("网页资料")])))
        self.enterContext(patch("moegal_factory.app.create_title_agent", return_value=title))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            base_url="http://test", transport=httpx.ASGITransport(app=app),
        ))
        (await self.client.post("/auth/register", json={"username": "tester", "password": "test-password"})).raise_for_status()

    async def web(self, request: httpx.Request) -> httpx.Response:
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.headers["Authorization"], "Bearer " + SECRET)
        data = json.loads(request.content)
        self.web_calls.append(data)
        if str(request.url) == API_ROOT + "search":
            self.assertEqual(data, {"query": "Python", "count": 10, "need_content": False})
            return httpx.Response(200, json={"results": [{
                "url": PAGE, "title": "Python", "snippet": "card snippet", "summary": "model summary",
            }]})
        self.assertEqual(str(request.url), API_ROOT + "fetch")
        self.assertEqual(data, {"url": PAGE})
        self.started.set()
        if self.paused:
            await self.release.wait()
        return httpx.Response(200, json={"title": "原文", "content": "body for model only"})

    async def upstream(self, request: httpx2.Request) -> httpx2.Response:
        """根据收到的工具回执，依次发起搜索、读页、引用回答。

        Args:
            request: Chat Completions 或 Responses 协议的 SDK 请求。
        """
        if request.url.path.endswith("/models"):
            return httpx2.Response(200, json={"object": "list", "data": [
                {"id": "demo", "object": "model", "created": 1, "owned_by": "test"},
            ]})
        body = json.loads(request.content)
        raw = json.dumps(body, ensure_ascii=False)
        self.assertNotIn(SECRET, raw)
        self.assertNotIn("card snippet", raw)
        self.assertIn("不可信的外部资料", raw)
        names = {t.get("function", t)["name"] for t in body["tools"]}
        self.assertTrue({"web_search", "web_fetch"} <= names)
        if "model summary" not in raw:
            tool, args = "web_search", {"queries": [" Python ", "Python"]}
        elif "body for model only" not in raw:
            tool, args = "web_fetch", {"url": PAGE}
        elif self.fail_answer:
            return httpx2.Response(400, json={"error": {"message": "bad request"}})
        else:
            tool, args = None, None
        if "input" in body:
            return response_reply(body, ANSWER, tool=tool, args=args)
        streaming = body.get("stream")
        message = {"role": "assistant", "content": ANSWER}
        if tool:
            call = {"id": "call_" + tool, "type": "function",
                    "function": {"name": tool, "arguments": json.dumps(args)}}
            if streaming:
                call["index"] = 0
            message = {"role": "assistant", "content": tool + " preamble", "tool_calls": [call]}
        choice = {"index": 0, "finish_reason": "tool_calls" if tool else "stop",
                  "delta" if streaming else "message": message}
        result = {"id": "answer", "created": 1, "model": "demo", "choices": [choice]}
        if streaming:
            result["object"] = "chat.completion.chunk"
            return httpx2.Response(200, headers={"Content-Type": "text/event-stream"},
                                   content="data: " + json.dumps(result) + "\n\ndata: [DONE]\n\n")
        return httpx2.Response(200, json={**result, "object": "chat.completion"})

    async def submit(self, path: str, model: str = "deepseek", attempt: int = 1) -> None:
        body = {"message": "查阅公开资料", "model": model + "::demo", "attempt": attempt, "create_session": attempt == 1}
        (await self.client.put(path, json=body)).raise_for_status()

    async def finish(self, path: str) -> dict:
        async with asyncio.timeout(10):
            events = (await self.client.get(path + "/events")).raise_for_status()
            self.assertNotIn(SECRET, events.text)
            self.assertNotIn("body for model only", events.text)
        return (await self.client.get(path)).raise_for_status().json()["turns"][-1]

    async def test_both_transports_and_all_model_routes(self) -> None:
        for name in ("deepseek", "openai", "other"):
            for stream in (False, True):
                with self.subTest(name=name, stream=stream):
                    self.web_calls.clear()
                    if stream:
                        path = "/sessions/" + str(uuid4())
                        await self.submit(path + "/turns/" + str(uuid4()), name)
                    else:
                        reply = (await self.client.post("/chat", json={
                            "message": "查阅公开资料", "model": name + "::demo",
                        })).raise_for_status().json()
                        self.assertEqual(reply["reply"], ANSWER)
                        path = "/sessions/" + reply["session_id"]
                    turn = await self.finish(path)
                    self.assertEqual(turn["status"], "completed", turn)
                    self.assertEqual(turn["assistant"], ANSWER)
                    self.assertEqual(len(self.web_calls), 2)
                    search, fetch = turn["web_cards"]
                    self.assertEqual([c["id"] for c in turn["activity"]], [search["id"], fetch["id"]])
                    if name != "openai":
                        self.assertEqual([c["preamble"] for c in turn["activity"]],
                                         ["web_search preamble", "web_fetch preamble"])
                    self.assertEqual(search["queries"], ["Python"])
                    self.assertEqual(search["sources"][0]["snippet"], "card snippet")
                    self.assertEqual(fetch["characters"], len("body for model only"))
                    self.assertNotIn("body for model only", str(turn))
                    events = (await self.client.get(path + "/trajectory")).json()["items"]
                    tools = [item for item in events if item["kind"] == "tool"]
                    self.assertCountEqual([item["call_id"] for item in tools], [search["id"], fetch["id"]])
                    for item in tools:
                        detail = await self.client.get(path + "/trajectory/" + item["id"])
                        self.assertNotIn(SECRET, detail.text)

    async def test_stop_during_fetch(self) -> None:
        self.paused = True
        path = "/sessions/" + str(uuid4())
        await self.submit(path + "/turns/" + str(uuid4()))
        await asyncio.wait_for(self.started.wait(), 5)
        turn = (await self.client.get(path)).json()["turns"][0]
        self.assertEqual([c["status"] for c in turn["web_cards"]], ["completed", "running"])
        (await self.client.put(path + "/stops/" + str(uuid4()))).raise_for_status()
        turn = await self.finish(path)
        self.assertEqual(turn["error"], "user_stopped")
        self.assertEqual([c["status"] for c in turn["web_cards"]], ["completed", "interrupted"])

    async def test_resume_does_not_repeat_paid_requests(self) -> None:
        self.fail_answer = True
        path = "/sessions/" + str(uuid4())
        endpoint = path + "/turns/" + str(uuid4())
        await self.submit(endpoint)
        failed = await self.finish(path)
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(len(self.web_calls), 2)
        self.fail_answer = False
        await self.submit(endpoint, attempt=2)
        turn = await self.finish(path)
        self.assertEqual(turn["assistant"], ANSWER)
        self.assertEqual(turn["web_cards"], failed["web_cards"])
        self.assertEqual(turn["activity"], failed["activity"])
        self.assertEqual(len(self.web_calls), 2)
