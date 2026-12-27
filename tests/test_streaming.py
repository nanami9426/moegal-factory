import asyncio
import json
import socket
import unittest
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import uvicorn
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    ModelMessage, ModelRequest, ModelResponse, TextPart, ThinkingPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, DeltaThinkingPart, DeltaToolCall, FunctionModel

from moegal_factory.app import app
from moegal_factory.chat.history import restore_timeline
from moegal_factory.chat.schemas import Turn
from moegal_factory.chat.stops import UserStopEvent
from moegal_factory.harness.web import DeepSeekWeb
from moegal_factory.harness.web.client import WebSearchResult
from moegal_factory.models.catalog import ModelOption
from moegal_factory.models.selection import select_model
from tests.services import sign_in, test_services


def timeline_parts(turn: dict) -> list[tuple[str, str]]:
    """提取各步的类型和内容，忽略计时等可选字段。

    Args:
        turn: 从实时快照或会话详情读取的一个轮次。
    """
    fields = {"thinking": "text", "text": "text", "tool": "name"}
    return [(item["kind"], item[fields.get(item["kind"], "id")]) for item in turn["timeline"]]


class TimelineTests(unittest.TestCase):
    def test_reused_call_ids_and_repeated_task_receipts(self) -> None:
        """跨步骤复用调用 ID 不会串卡，续答取回同一任务时只展示一次卡片。"""
        turn = Turn(
            id="turn", user="提交任务", assistant="已提交。", attempt=2,
            model=ModelOption(id="test", name="测试"), created_at=datetime.now(UTC),
        )
        messages: list[ModelMessage] = []
        for name, call_id, result in (
            ("list_uploads", "same", []),
            ("submit_command", "same", {"id": "first"}),
            ("submit_command", "retry", {"id": "first"}),
            ("submit_command", "same", {"id": "second"}),
        ):
            messages.append(ModelResponse(parts=[ToolCallPart(name, {}, tool_call_id=call_id)]))
            messages.append(ModelRequest(parts=[ToolReturnPart(name, result, tool_call_id=call_id)]))
        messages.append(ModelResponse(parts=[ThinkingPart("核对任务。"), TextPart(turn.assistant)]))

        restore_timeline(turn, messages)
        self.assertEqual(timeline_parts(turn.model_dump()), [
            ("tool", "list_uploads"), ("task", "first"),
            ("tool", "submit_command"), ("task", "second"),
            ("thinking", "核对任务。"), ("text", "已提交。"),
        ])
        self.assertEqual([item.id for item in turn.activity], ["first", "second"])


class StreamingTests(unittest.IsolatedAsyncioTestCase):
    local = False

    async def asyncSetUp(self):
        await self.enterAsyncContext(test_services(local=self.local))
        self.first_chunk = asyncio.Event()
        self.more_thinking = asyncio.Event()
        self.more_thinking.set()
        self.start_answer = asyncio.Event()
        self.start_answer.set()
        self.last_chunk = asyncio.Event()
        self.release_title = asyncio.Event()
        self.title_started = asyncio.Event()
        self.title_cancelled = asyncio.Event()
        self.calls = []
        self.fail_reply = False

        async def stream(messages, _info):
            self.calls.append([p.content for m in messages for p in m.parts if isinstance(p, UserPromptPart) and isinstance(p.content, str) and not p.content.startswith("<system>")])
            await self.first_chunk.wait()
            yield {0: DeltaThinkingPart(content="先看提问。", signature="private signature")}
            await self.more_thinking.wait()
            yield {0: DeltaThinkingPart(content="\n再整理答案。")}
            await self.start_answer.wait()
            yield "第一段"
            await self.last_chunk.wait()
            if self.fail_reply:
                raise ModelHTTPError(status_code=503, model_name="test", body="private upstream error")
            yield "，第二段。"

        async def title(_messages, _info):
            self.title_started.set()
            try:
                await self.release_title.wait()
            except asyncio.CancelledError:
                self.title_cancelled.set()
                raise
            return ModelResponse(parts=[TextPart("生成的标题")])

        self.enterContext(patch("moegal_factory.app.create_provider"))
        self.enterContext(patch("moegal_factory.app.create_agent", return_value=Agent(FunctionModel(stream_function=stream))))
        self.enterContext(patch("moegal_factory.app.create_title_agent", return_value=Agent(FunctionModel(title))))
        self.harness = await self.enterAsyncContext(AsyncExitStack())
        await self.harness.enter_async_context(app.router.lifespan_context(app))

        # ASGITransport buffers streaming responses. A real socket exercises SSE flushing and disconnects.
        sock = self.enterContext(socket.socket())
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error", ws="none"))
        task = asyncio.create_task(server.serve(sockets=[sock]))

        async def stop_server():
            server.should_exit = True
            await asyncio.wait_for(task, 5)

        self.addAsyncCleanup(stop_server)
        async with asyncio.timeout(5):
            while not server.started:
                await asyncio.sleep(.01)
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{sock.getsockname()[1]}", timeout=5, trust_env=False))
        await sign_in(self.client, self.local)
        self.session = f"/sessions/{uuid4()}"
        self.submit = f"{self.session}/turns/{uuid4()}"
        self.question = "一个很长的首条提问 " + "夏" * 24
        self.body = {"message": self.question, "create_session": True}

    @asynccontextmanager
    async def events(self):
        async with self.client.stream("GET", self.session + "/events") as response:
            self.assertEqual(response.status_code, 200)
            self.assertIn("text/event-stream", response.headers["content-type"])
            lines = response.aiter_lines()

            async def next_event():
                async with asyncio.timeout(5):
                    async for line in lines:
                        if line.startswith("data: "):
                            self.assertNotIn("private", line)
                            return json.loads(line[6:])
                self.fail("event stream ended unexpectedly")

            yield next_event

    async def test_rename_during_first_reply_keeps_stream_and_skips_auto_title(self) -> None:
        (await self.client.put(self.submit, json=self.body)).raise_for_status()
        async with self.events() as event:
            await event()
            result = await self.client.patch(self.session, json={"title": "手动标题"})
            self.assertFalse(result.raise_for_status().json()["title_pending"])
            snapshot = (await event())["session"]
            self.assertEqual((snapshot["title"], snapshot["turns"][0]["status"]), ("手动标题", "streaming"))
            self.assertFalse((await self.client.get("/sessions")).json()["sessions"][0]["title_pending"])
            self.first_chunk.set()
            self.last_chunk.set()
            self.release_title.set()
            while True:
                message = await event()
                if message["type"] == "snapshot" and message["session"]["turns"][0]["status"] == "completed":
                    break
        detail = (await self.client.get(self.session)).json()
        self.assertEqual((detail["title"], detail["turns"][0]["assistant"]), ("手动标题", "第一段，第二段。"))
        self.assertFalse(self.title_started.is_set())

    async def test_rename_cancels_pending_auto_title(self) -> None:
        self.first_chunk.set()
        self.last_chunk.set()
        (await self.client.put(self.submit, json=self.body)).raise_for_status()
        await asyncio.wait_for(self.title_started.wait(), 5)
        (await self.client.patch(self.session, json={"title": "新标题"})).raise_for_status()
        await asyncio.wait_for(self.title_cancelled.wait(), 5)
        detail = (await self.client.get(self.session)).json()
        self.assertEqual((detail["title"], detail["title_pending"]), ("新标题", False))

    async def test_reconnect_before_and_after_first_chunk_and_receive_title(self):
        self.more_thinking.clear()
        self.start_answer.clear()
        receipts = await asyncio.gather(*(self.client.put(self.submit, json=self.body) for _ in range(2)))
        self.assertEqual([r.status_code for r in receipts], [202, 202])
        summary, = (await self.client.get("/sessions")).json()["sessions"]
        self.assertEqual(summary["title"], self.question[:24] + "…")
        async with self.events() as event:
            initial = (await event())["session"]
            self.assertTrue(initial["title_pending"])
            self.assertEqual([(t["user"], t["assistant"], t["status"]) for t in initial["turns"]],
                             [(self.question, "", "streaming")])
        async with self.events() as event:
            await event()
            self.first_chunk.set()
            thinking, = (await event())["session"]["turns"]
            self.assertTrue(thinking["thinking_started_at"])
            self.assertEqual((thinking["thinking"], thinking["assistant"]), ("先看提问。", ""))
        async with self.events() as event:
            resumed, = (await event())["session"]["turns"]
            self.assertEqual(resumed, thinking)
            self.more_thinking.set()
            self.assertEqual(await event(), {"type": "thinking_delta", "turn_id": thinking["id"], "text": "\n再整理答案。"})
        async with self.events() as event:
            resumed, = (await event())["session"]["turns"]
            self.assertEqual((resumed["thinking"], resumed["assistant"]), ("先看提问。\n再整理答案。", ""))
            self.start_answer.set()
            delta = await event()
            self.assertEqual((delta["type"], delta["text"]), ("delta", "第一段"))
        # Both clients have disconnected while the producer is waiting on the last chunk.
        saved = (await self.client.get(self.session)).json()
        self.assertEqual(saved["turns"][0]["assistant"], "第一段")
        async with self.events() as event:
            self.assertEqual((await event())["session"]["turns"][0]["assistant"], "第一段")
            self.last_chunk.set()
            while True:
                update = await event()
                if update["type"] == "snapshot" and update["session"]["turns"][0]["status"] == "completed":
                    break
            self.assertEqual(update["session"]["turns"][0]["assistant"], "第一段，第二段。")
            self.assertEqual(update["session"]["turns"][0]["thinking"], resumed["thinking"])
            self.release_title.set()
            while (update := await event())["session"]["title_pending"]:
                pass
            self.assertEqual(update["session"]["title"], "生成的标题")
        replay = (await self.client.put(self.submit, json=self.body)).json()
        self.assertEqual(len(replay["turns"]), 1)
        self.assertEqual(self.calls, [[self.question]])
        conflict = await self.client.put(self.submit, json={**self.body, "message": "不同内容"})
        self.assertEqual(conflict.status_code, 409)

    async def test_thinking_survives_tool_calls_and_reload(self) -> None:
        """实时快照、完成快照和重读历史都按实际位置展示工具前后的思考。"""
        async def stream(
            messages: list[ModelMessage],
            _info: AgentInfo,
        ) -> AsyncIterator[str | dict[int, DeltaThinkingPart] | dict[int, DeltaToolCall]]:
            part = messages[-1].parts[-1]
            if isinstance(part, UserPromptPart):
                yield {0: DeltaThinkingPart(content="先检查附件。", signature="private signature")}
                yield {1: DeltaToolCall(name="list_uploads", json_args="{}", tool_call_id=str(uuid4()))}
                return
            self.assertIsInstance(part, ToolReturnPart)
            if final_thought:
                yield {0: DeltaThinkingPart(content=final_thought)}
            ready.set()
            await release.wait()
            yield "检查完毕。"

        self.release_title.set()
        self.enterContext(patch.object(app.state, "agent", Agent(FunctionModel(stream_function=stream))))
        for final_thought, expected in (("核对结果。", "先检查附件。\n\n核对结果。"), ("", "先检查附件。")):
            with self.subTest(final_thought=final_thought):
                ready, release = asyncio.Event(), asyncio.Event()
                steps = [("thinking", "先检查附件。"), ("tool", "list_uploads")]
                if final_thought:
                    steps.append(("thinking", final_thought))
                self.session = f"/sessions/{uuid4()}"
                (await self.client.put(f"{self.session}/turns/{uuid4()}", json=self.body)).raise_for_status()
                # 正文还没开始时重新订阅，检查已发生的各步不会被合并。
                await asyncio.wait_for(ready.wait(), 5)
                async with self.events() as event:
                    try:
                        live, = (await event())["session"]["turns"]
                        self.assertEqual(live["status"], "streaming")
                        self.assertEqual(timeline_parts(live), steps)
                    finally:
                        release.set()
                    while True:
                        update = await event()
                        if update["type"] == "snapshot":
                            turn, = update["session"]["turns"]
                            if turn["status"] != "streaming":
                                break
                steps.append(("text", "检查完毕。"))
                self.assertEqual((turn["status"], turn["assistant"]), ("completed", "检查完毕。"))
                self.assertEqual(timeline_parts(turn), steps)
                self.assertEqual(turn["thinking"], expected)
                saved, = (await self.client.get(self.session)).raise_for_status().json()["turns"]
                self.assertEqual(timeline_parts(saved), steps)
                self.assertEqual(saved["thinking"], expected)

    async def test_timeline_keeps_mixed_tools_and_intermediate_text_in_order(self) -> None:
        """普通工具按名称显示，已有卡片的联网操作只在原位置出现一次。"""
        async def stream(
            messages: list[ModelMessage],
            _info: AgentInfo,
        ) -> AsyncIterator[str | dict[int, DeltaThinkingPart] | dict[int, DeltaToolCall]]:
            part = messages[-1].parts[-1]
            if isinstance(part, UserPromptPart):
                yield {0: DeltaThinkingPart(content="先检查附件。")}
                yield {1: DeltaToolCall(name="list_uploads", json_args="{}", tool_call_id="uploads")}
            elif isinstance(part, ToolReturnPart) and part.tool_name == "list_uploads":
                yield {0: DeltaThinkingPart(content="附件没有相关信息。")}
                yield "我再查一下网页。"
                yield {1: DeltaToolCall(
                    name="web_search", json_args='{"queries":["demo"]}', tool_call_id="search",
                )}
            else:
                yield {0: DeltaThinkingPart(content="核对搜索结果。")}
                yield "没有找到资料。"

        searching, release = asyncio.Event(), asyncio.Event()

        async def search(queries: list[str]) -> WebSearchResult:
            searching.set()
            await release.wait()
            return WebSearchResult()

        web = AsyncMock(spec=DeepSeekWeb)
        web.search.side_effect = search
        self.enterContext(patch.object(app.state.sessions, "web", web))
        self.enterContext(patch.object(app.state, "agent", Agent(FunctionModel(stream_function=stream))))
        self.release_title.set()
        (await self.client.put(self.submit, json=self.body)).raise_for_status()
        try:
            await asyncio.wait_for(searching.wait(), 5)
            live, = (await self.client.get(self.session)).raise_for_status().json()["turns"]
            card, = live["web_cards"]
            self.assertEqual(card["status"], "running")
            steps = [
                ("thinking", "先检查附件。"), ("tool", "list_uploads"),
                ("thinking", "附件没有相关信息。"), ("text", "我再查一下网页。"),
                ("web", card["id"]),
            ]
            self.assertEqual(timeline_parts(live), steps)
        finally:
            release.set()
        (await self.client.get(self.session + "/events")).raise_for_status()
        saved, = (await self.client.get(self.session)).raise_for_status().json()["turns"]
        self.assertEqual(saved["status"], "completed")
        self.assertEqual(timeline_parts(saved), [*steps, ("thinking", "核对搜索结果。"), ("text", "没有找到资料。")])

    async def test_stop_preserves_partial_reply_and_delivers_notice_only_on_next_user_turn(self):
        self.first_chunk.set()
        self.release_title.set()
        await self.client.put(self.submit, json=self.body)
        async with self.events() as event:
            while True:
                update = await event()
                if "第一段" in str(update):
                    break
        queued_id = str(uuid4())
        queued_url = f"{self.session}/turns/{queued_id}"
        await self.client.put(queued_url, json={"message": "排队的提问"})
        stop_url = f"{self.session}/stops/{uuid4()}"
        receipt = await self.client.put(stop_url)
        self.assertEqual(receipt.json()["outcome"], "stopping")
        await self.client.get(self.session + "/events")
        detail = (await self.client.get(self.session)).json()
        self.assertEqual(detail["queued_messages"], [])
        self.assertEqual(detail["last_stop"]["outcome"], "stopped")
        self.assertEqual([(t["assistant"], t["error"]) for t in detail["turns"]], [("第一段", "user_stopped")])
        self.assertEqual((await self.client.put(queued_url, json={"message": "排队的提问"})).status_code, 409)
        await self.harness.aclose()
        await self.harness.enter_async_context(app.router.lifespan_context(app))
        for question in ["接下来", "再来"]:
            await self.client.put(f"{self.session}/turns/{uuid4()}", json={"message": question})
            self.assertEqual((await self.client.put(stop_url)).json()["outcome"], "stopped")
            self.last_chunk.set()
            await self.client.get(self.session + "/events")
        key = self.session.split("/")[-1]
        store = app.state.sessions.store
        history = await store.read_history((await store.read_record(key)).head_id)
        notices = [(entry.message.run_id, part.content) for entry in history for part in entry.message.parts
                   if isinstance(part, UserStopEvent)]
        turns = (await self.client.get(self.session)).json()["turns"]
        self.assertEqual(notices, [(turns[1]["id"], "用户已中止上一轮工作。请根据用户本次的新消息继续。")])
        self.assertEqual([t["status"] for t in turns], ["failed", "completed", "completed"])
        already_done = await self.client.put(f"{self.session}/stops/{uuid4()}")
        self.assertEqual(already_done.json()["outcome"], "finished")

    async def test_stop_clears_a_waiting_submission_without_creating_a_stop_notice(self):
        self.first_chunk.set()
        self.last_chunk.set()
        self.release_title.set()
        await self.client.put(self.submit, json=self.body)
        await self.client.get(self.session + "/events")
        looking, release = asyncio.Event(), asyncio.Event()
        async def slow_selection(*args):
            looking.set()
            await release.wait()
            return await select_model(*args)
        url = f"{self.session}/turns/{uuid4()}"
        with patch("moegal_factory.chat.routes.select_model", slow_selection):
            delayed = asyncio.create_task(self.client.put(url, json={"message": "等待提交"}))
            try:
                await asyncio.wait_for(looking.wait(), 5)
                cancelled = await self.client.put(f"{self.session}/stops/{uuid4()}")
                self.assertEqual(cancelled.json()["outcome"], "queue_cleared")
            finally:
                release.set()
            self.assertEqual((await delayed).json()["detail"]["code"], "message_cancelled")
        self.assertEqual((await self.client.put(url, json={"message": "等待提交"})).status_code, 409)
        await self.client.put(f"{self.session}/turns/{uuid4()}", json={"message": "新的问题"})
        await self.client.get(self.session + "/events")
        key = self.session.split("/")[-1]
        store = app.state.sessions.store
        history = await store.read_history((await store.read_record(key)).head_id)
        self.assertFalse(any(isinstance(p, UserStopEvent) for entry in history for p in entry.message.parts))

    async def test_partial_failure_and_explicit_idempotent_retry(self):
        self.first_chunk.set()
        self.fail_reply = True
        await self.client.put(self.submit, json=self.body)
        self.last_chunk.set()
        await self.client.get(self.session + "/events")
        failed, = (await self.client.get(self.session)).json()["turns"]
        self.assertEqual((failed["status"], failed["assistant"]), ("failed", "第一段"))
        self.assertEqual(failed["thinking"], "先看提问。\n再整理答案。")
        await self.client.put(self.submit, json=self.body)
        self.assertEqual(len(self.calls), 3)

        self.fail_reply = False
        self.release_title.set()
        retry = {"message": self.question, "attempt": 2}
        await asyncio.gather(*(self.client.put(self.submit, json=retry) for _ in range(2)))
        await self.client.get(self.session + "/events")
        done, = (await self.client.get(self.session)).json()["turns"]
        self.assertEqual((done["id"], done["status"], done["attempt"]), (failed["id"], "completed", 2))
        self.assertEqual(done["thinking"], failed["thinking"])
        self.assertEqual(self.calls, [[self.question]] * 4)

    async def test_delete_stops_stream_and_queued_turns(self):
        self.start_answer.clear()
        await self.client.put(self.submit, json=self.body)
        await self.client.put(f"{self.session}/turns/{uuid4()}", json={"message": "排队中"})
        async with self.events() as event:
            detail = (await event())["session"]
            self.assertEqual(len(detail["turns"]), 1)
            self.assertEqual([m["user"] for m in detail["queued_messages"]], ["排队中"])
            self.first_chunk.set()
            self.assertEqual((await event())["type"], "snapshot")
            self.assertEqual((await self.client.delete(self.session)).status_code, 204)
            while (update := await event())["type"] == "thinking_delta":
                pass
            self.assertEqual(update, {"type": "deleted", "session_id": self.session.rsplit("/", 1)[1]})
        self.assertEqual(self.calls, [[self.question]])
        self.assertEqual((await self.client.get(self.session)).status_code, 404)
        self.assertEqual((await self.client.get(self.session + "/events")).status_code, 404)
        self.assertEqual((await self.client.put(self.submit, json=self.body)).status_code, 410)
        self.assertEqual((await self.client.get("/sessions")).json()["sessions"], [])

    async def test_delete_project_stops_live_stream_and_rejects_queued_replays(self):
        project = (await self.client.post("/workspaces", json={"name": "夏日"})).json()["id"]
        body = {**self.body, "workspace_id": project}
        self.assertEqual((await self.client.put(self.submit, json=body)).status_code, 202)
        async with self.events() as event:
            self.assertEqual((await event())["session"]["workspace_id"], project)
            self.assertEqual((await self.client.delete("/workspaces/" + project)).status_code, 204)
            self.assertEqual((await event())["type"], "deleted")
        self.assertEqual((await self.client.put(self.submit, json=body)).status_code, 410)
        self.assertEqual((await self.client.put(f"/sessions/{uuid4()}/turns/{uuid4()}", json=body)).status_code, 404)
        self.assertEqual((await self.client.get("/sessions")).json()["sessions"], [])

    async def test_delete_completed_reply_cancels_title_and_survives_restart(self):
        self.first_chunk.set()
        self.last_chunk.set()
        await self.client.put(self.submit, json=self.body)
        await asyncio.wait_for(self.title_started.wait(), 3)
        self.assertEqual((await self.client.delete(self.session)).status_code, 204)
        await asyncio.wait_for(self.title_cancelled.wait(), 3)
        self.assertEqual((await self.client.delete(self.session)).status_code, 204)
        await self.harness.aclose()
        async with app.router.lifespan_context(app):
            self.assertEqual((await self.client.get("/sessions")).json()["sessions"], [])
            self.assertEqual((await self.client.put(self.submit, json=self.body)).status_code, 410)

    async def test_delete_before_first_request_reaches_server(self):
        self.assertEqual((await self.client.delete(self.session)).status_code, 204)
        self.assertEqual((await self.client.put(self.submit, json=self.body)).status_code, 410)
        self.assertEqual(self.calls, [])

    async def test_delete_while_first_submission_waits_for_the_model_catalog(self):
        lookup = asyncio.Event()
        release = asyncio.Event()

        async def slow_lookup(*args):
            lookup.set()
            await release.wait()
            return await select_model(*args)

        with patch("moegal_factory.chat.routes.select_model", slow_lookup):
            pending = asyncio.create_task(self.client.put(self.submit, json=self.body))
            try:
                await asyncio.wait_for(lookup.wait(), 3)
                removed = await asyncio.wait_for(self.client.delete(self.session), 3)
                self.assertEqual(removed.status_code, 204)
            finally:
                release.set()
            self.assertEqual((await pending).status_code, 410)
        self.assertEqual((await self.client.get("/sessions")).json()["sessions"], [])
        self.assertEqual(self.calls, [])

    async def test_queued_turns_use_committed_context_once(self):
        await self.client.put(self.submit, json=self.body)
        messages = [(str(uuid4()), text) for text in ("再讲一点", "取消这条", "最后一个问题")]
        for tid, text in messages:
            path = f"{self.session}/turns/{tid}"
            for _ in range(2):
                queued = await self.client.put(path, json={"message": text})
                self.assertEqual(queued.status_code, 202)
        self.assertEqual([t["status"] for t in queued.json()["turns"]], ["streaming"])
        self.assertEqual([m["id"] for m in queued.json()["queued_messages"]], [tid for tid, _ in messages])
        cancel_id, cancel_text = messages[1]
        for _ in range(2):
            self.assertEqual((await self.client.delete(f"{self.session}/queued-messages/{cancel_id}")).status_code, 204)
        replay = await self.client.put(f"{self.session}/turns/{cancel_id}", json={"message": cancel_text})
        self.assertEqual(replay.json()["detail"]["code"], "message_cancelled")
        self.first_chunk.set()
        self.last_chunk.set()
        self.release_title.set()
        await self.client.get(self.session + "/events")
        self.assertEqual(self.calls, [[self.question], [self.question, "再讲一点"], [self.question, "再讲一点", "最后一个问题"]])
        end = (await self.client.get(self.session)).json()
        self.assertEqual([t["status"] for t in end["turns"]], ["completed"] * 3)
        self.assertFalse(end["queued_messages"])
        self.assertEqual((await self.client.delete(f"{self.session}/queued-messages/{messages[0][0]}")).status_code, 409)

    async def test_unstarted_messages_resume_after_harness_restart(self):
        await self.client.put(self.submit, json=self.body)
        followup = await self.client.put(f"{self.session}/turns/{uuid4()}", json={"message": "重启后继续"})
        self.assertEqual(followup.json()["queued_messages"][0]["user"], "重启后继续")
        await self.harness.aclose()
        self.first_chunk.set()
        self.last_chunk.set()
        self.release_title.set()
        await self.harness.enter_async_context(app.router.lifespan_context(app))
        await self.client.get(self.session + "/events")
        detail = (await self.client.get(self.session)).json()
        self.assertFalse(detail["queued_messages"])
        self.assertEqual([(t["user"], t["status"]) for t in detail["turns"]],
                         [(self.question, "failed"), ("重启后继续", "completed")])

    async def test_foreign_account_cannot_access_or_stop_a_running_turn(self):
        await self.client.put(self.submit, json=self.body)
        async with httpx.AsyncClient(base_url=self.client.base_url, timeout=3, trust_env=False) as other:
            if self.local:
                self.assertEqual((await other.get("/sessions")).status_code, 401)
            else:
                await sign_in(other, False, "other")
                self.assertEqual((await other.get("/sessions")).json()["sessions"], [])
            requests = [
                other.get(self.session), other.get(self.session + "/events"), other.delete(self.session),
                other.put(f"{self.session}/stops/{uuid4()}"),
                other.put(self.submit, json=self.body), other.put(self.submit, json={**self.body, "attempt": 2}),
                other.post("/chat", json={"message": "continue", "session_id": self.session.rsplit("/", 1)[1]}),
            ]
            self.assertEqual([r.status_code for r in await asyncio.gather(*requests)], [401 if self.local else 404] * len(requests))
            self.first_chunk.set()
            self.last_chunk.set()
            self.release_title.set()
            await self.client.get(self.session + "/events")
            self.assertEqual((await self.client.get(self.session)).json()["turns"][0]["status"], "completed")
            self.assertEqual((await self.client.delete(self.session)).status_code, 204)
            self.assertEqual((await other.delete(self.session)).status_code, 401 if self.local else 404)

    async def test_logout_ends_existing_stream_before_next_chunk(self):
        await self.client.put(self.submit, json=self.body)
        async with self.client.stream("GET", self.session + "/events") as stream:
            lines = stream.aiter_lines()
            self.assertIn("snapshot", await anext(lines))
            self.assertEqual((await self.client.post("/auth/logout")).status_code, 204)
            self.first_chunk.set()
            self.last_chunk.set()
            self.release_title.set()
            async with asyncio.timeout(5):
                self.assertFalse(any([line.startswith("data:") async for line in lines]))

    async def test_restart_preserves_an_interrupted_turn_for_retry(self):
        self.more_thinking.clear()
        self.start_answer.clear()
        await self.client.put(self.submit, json=self.body)
        async with self.events() as event:
            await event()
            self.first_chunk.set()
            self.assertTrue((await event())["session"]["turns"][0]["thinking_started_at"])
            self.more_thinking.set()
            self.assertEqual((await event())["type"], "thinking_delta")
            self.start_answer.set()
            self.assertEqual((await event())["text"], "第一段")
        await self.harness.aclose()
        async with app.router.lifespan_context(app):
            detail = (await self.client.put(self.submit, json=self.body)).json()
            interrupted, = detail["turns"]
            self.assertFalse(detail["title_pending"])
            self.assertEqual((interrupted["status"], interrupted["assistant"], interrupted["error"]),
                             ("failed", "第一段", "interrupted"))
            self.assertEqual(interrupted["thinking"], "先看提问。\n再整理答案。")
            self.assertEqual(len(self.calls), 1)
            self.last_chunk.set()
            self.release_title.set()
            await self.client.put(self.submit, json={"message": self.question, "attempt": 2})
            await self.client.get(self.session + "/events")
            finished, = (await self.client.get(self.session)).json()["turns"]
            self.assertEqual((finished["id"], finished["attempt"], finished["status"]), (interrupted["id"], 2, "completed"))
