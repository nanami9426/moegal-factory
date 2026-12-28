import json
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
from pydantic_ai import Agent, Conversation
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.deepseek import DeepSeekProvider
from pydantic_ai.toolsets import FunctionToolset
from pydantic_ai.usage import RequestUsage
from pydantic_ai_harness.compaction import estimate_token_count
from pydantic_ai_harness.detect_loops import LoopDetectedError

from moegal_factory.chat.jobs import RunJobs
from moegal_factory.chat.recovery import RecoveryEffects, RecoveryStore, UNKNOWN_RESULT
from moegal_factory.harness.compaction import ContextCompaction
from moegal_factory.harness.policy import CacheMonitors
from moegal_factory.harness.run import ChatRun
from moegal_factory.models.catalog import ModelOption


def make_run(agent: Agent, tools: FunctionToolset, **kwargs) -> ChatRun:
    @asynccontextmanager
    async def toolsets():
        yield [tools]

    choice = kwargs.pop("choice", ModelOption(id="deepseek-flash", name="Flash"))
    return ChatRun(agent, "owner", str(uuid4()), None, choice, None, toolsets(), **kwargs)


class ExecutionPolicyTests(unittest.IsolatedAsyncioTestCase):
    def test_model_switch_reestablishes_cache_baseline(self):
        monitors = CacheMonitors()
        flash = monitors.for_run("s", "flash", "Flash", False, True)
        self.assertIs(flash, monitors.for_run("s", "flash", "Flash", False, True))
        pro = monitors.for_run("s", "pro", "Pro", False, True)
        self.assertIsNot(flash, pro)
        self.assertIsNot(flash, monitors.for_run("s", "flash", "Flash", False, True))
        self.assertIsNot(pro, monitors.for_run("another", "pro", "Pro", False, True))
        local = monitors.for_run("s", "flash", "Flash", False, True, environment="windows")
        self.assertIs(local, monitors.for_run("s", "flash", "Flash", False, True, environment="windows"))
        self.assertIsNot(local, monitors.for_run("s", "flash", "Flash", False, True, environment="sandbox"))

    async def test_more_than_one_hundred_productive_requests(self):
        calls = []
        tools = FunctionToolset()

        @tools.tool_plain
        def work(index: int) -> dict:
            calls.append(index)
            return {"written": index}

        def respond(messages, info):
            if len(calls) == 105:
                return ModelResponse(parts=[TextPart("全部完成")])
            return ModelResponse(parts=[ToolCallPart("work", {"index": len(calls)})])

        result = await make_run(Agent(FunctionModel(respond)), tools).reply("完成批量工作", Conversation())
        self.assertEqual(result.output, "全部完成")
        self.assertEqual(calls, list(range(105)))

    async def test_long_run_can_compact_repeatedly_without_an_inherited_request_limit(self):
        calls = []
        summaries = []
        tools = FunctionToolset()

        @tools.tool_plain
        def work(index: int) -> dict:
            calls.append(index)
            return {"index": index, "data": "实际工作结果。" * 120}

        def respond(messages, info):
            if info.model_settings.get("tool_choice") == "none":
                summaries.append(1)
                return ModelResponse(parts=[TextPart("已保存前面的工作和进度。")])
            if len(calls) == 105:
                return ModelResponse(parts=[TextPart("全部完成")])
            return ModelResponse(parts=[ToolCallPart("work", {"index": len(calls)})],
                                 usage=RequestUsage(input_tokens=estimate_token_count(messages), output_tokens=20))

        choice = ModelOption(id="deepseek-flash", name="Flash", context_window=4096)
        compaction = ContextCompaction(choice, "session")
        run = make_run(Agent(FunctionModel(respond)), tools, choice=choice, compaction=compaction)
        result = await run.reply("完成所有步骤", Conversation())
        self.assertEqual(result.output, "全部完成")
        self.assertEqual(calls, list(range(105)))
        self.assertGreater(len(summaries), 1)

    async def test_same_result_warns_then_pauses(self):
        calls = []
        tools = FunctionToolset()

        @tools.tool_plain
        def status() -> dict:
            calls.append(1)
            return {"state": "unchanged"}

        def respond(messages, info):
            return ModelResponse(parts=[ToolCallPart("status", {})])

        with self.assertRaises(LoopDetectedError):
            await make_run(Agent(FunctionModel(respond)), tools).reply("检查", Conversation())
        self.assertGreaterEqual(len(calls), 6)
        self.assertLess(len(calls), 12)

    async def test_upstream_retry_only_repeats_model_step(self):
        tools = FunctionToolset()
        calls = []
        failures = []

        @tools.tool_plain
        def work() -> dict:
            calls.append(1)
            return {"done": True}

        def respond(messages, info):
            if not calls:
                return ModelResponse(parts=[ToolCallPart("work", {})])
            if len(failures) < 2:
                failures.append(1)
                raise ModelHTTPError(503, "function", {"message": "temporary"})
            return ModelResponse(parts=[TextPart("完成")])

        result = await make_run(Agent(FunctionModel(respond)), tools).reply("执行", Conversation())
        self.assertEqual(result.output, "完成")
        self.assertEqual(calls, [1])
        self.assertEqual(len(failures), 2)

    async def test_task_result_wait_and_terminal_collection(self):
        queue = AsyncMock()
        job = str(uuid4())
        now = datetime.now(timezone.utc)
        row = {"id": job, "command": "sleep 1", "description": "等待", "created": now,
               "execution_environment": "sandbox",
               "state": "running", "snapshot": "{}", "list_hidden": False, "cancel_requested": False}
        finished = {**row, "state": "completed", "snapshot": json.dumps({"result": {"exit_code": 0}})}
        queue.scoped.return_value = row
        queue.wait_terminal.return_value = finished
        jobs = RunJobs(queue, "owner", "session", "turn", None, "deepseek-flash", "等待")
        for _ in range(2):
            self.assertEqual((await jobs.get_task_result(job))["state"], "running")
        result = await jobs.get_task_result(job)
        queue.wait_terminal.assert_awaited_once_with("owner", "session", job, 30)
        self.assertEqual(result["state"], "completed")
        self.assertEqual(jobs.seen[job], 2)

    async def test_wait_timeout_yields_without_changing_tool_schema(self):
        queue = AsyncMock()
        job = str(uuid4())
        row = {
            "id": job, "command": "sleep 60", "description": "等待",
            "execution_environment": "sandbox",
            "created": datetime.now(timezone.utc), "state": "running", "snapshot": "{}",
            "list_hidden": False, "cancel_requested": False, "delivered": 0,
            "confirm_later": False, "prompt": "等待",
        }
        queue.scoped.return_value = row
        queue.wait_terminal.return_value = row
        queue.refresh_pending.return_value = [row]
        jobs = RunJobs(queue, "owner", "session", "turn", None, "deepseek-flash", "等待")
        tools = FunctionToolset()
        schemas = []

        @tools.tool_plain
        async def get_task_result() -> dict:
            return await jobs.get_task_result(job, wait=True, timeout_seconds=1)

        def respond(messages, info):
            schemas.append([tool.name for tool in info.function_tools])
            if len(schemas) == 1:
                return ModelResponse(parts=[ToolCallPart("get_task_result", {})])
            self.assertEqual(info.model_settings["tool_choice"], "none")
            return ModelResponse(parts=[TextPart("等待完成后继续。")])

        result = await make_run(Agent(FunctionModel(respond)), tools, jobs=jobs).reply("等待", Conversation())
        self.assertEqual(result.output, "等待完成后继续。")
        self.assertEqual(schemas[0], schemas[1])
        self.assertEqual(jobs.waiting, {job})
        self.assertTrue(jobs.yielding)

    async def test_wait_timeout_preserves_actual_deepseek_wire_prefix(self):
        requests = []
        queue = AsyncMock()
        job = str(uuid4())
        row = {
            "id": job, "command": "render", "description": "渲染",
            "execution_environment": "sandbox",
            "created": datetime.now(timezone.utc), "state": "running", "snapshot": "{}",
            "list_hidden": False, "cancel_requested": False, "delivered": 0,
            "confirm_later": False, "prompt": "渲染",
        }
        queue.scoped.return_value = row
        queue.wait_terminal.return_value = row
        queue.refresh_pending.return_value = [row]
        jobs = RunJobs(queue, "owner", "session", "turn", None, "deepseek-flash", "渲染")
        tools = FunctionToolset()

        @tools.tool_plain
        async def get_task_result() -> dict:
            return await jobs.get_task_result(job, wait=True, timeout_seconds=1)

        def upstream(request: httpx.Request) -> httpx.Response:
            requests.append(json.loads(request.content))
            if len(requests) == 1:
                message = {"role": "assistant", "content": None, "reasoning_content": "等待",
                           "tool_calls": [{"id": "task", "type": "function",
                                           "function": {"name": "get_task_result", "arguments": "{}"}}]}
                finish = "tool_calls"
            else:
                message = {"role": "assistant", "content": "完成后会继续。"}
                finish = "stop"
            return httpx.Response(200, json={
                "id": str(len(requests)), "object": "chat.completion", "created": 1,
                "model": "deepseek-flash",
                "choices": [{"index": 0, "finish_reason": finish, "message": message}],
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            agent = Agent(OpenAIChatModel("deepseek-flash", provider=DeepSeekProvider(api_key="mock", http_client=client)))
            await make_run(agent, tools, jobs=jobs).reply("等待渲染", Conversation())
        first, last = requests
        self.assertEqual(first["tools"], last["tools"])
        self.assertEqual((first["tool_choice"], last["tool_choice"]), ("auto", "none"))
        self.assertEqual(first["messages"], last["messages"][:len(first["messages"])])

    async def test_wire_prefix_stays_stable_across_dates(self):
        requests = []

        def upstream(request: httpx.Request) -> httpx.Response:
            requests.append(json.loads(request.content))
            return httpx.Response(200, json={
                "id": str(len(requests)), "object": "chat.completion", "created": 1, "model": "deepseek-flash",
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "收到"}}],
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            agent = Agent(OpenAIChatModel("deepseek-flash", provider=DeepSeekProvider(api_key="mock", http_client=client)))
            tools = FunctionToolset()

            @tools.tool_plain
            def lookup() -> str:
                return "result"

            first = await make_run(agent, tools, local_time=datetime(2026, 12, 8, tzinfo=timezone.utc)).reply(
                "第一问", Conversation())
            await make_run(agent, tools, local_time=datetime(2026, 12, 9, tzinfo=timezone.utc)).reply(
                "第二问", first.conversation)
        self.assertEqual(requests[0]["tools"], requests[1]["tools"])
        self.assertEqual(requests[0]["messages"], requests[1]["messages"][:len(requests[0]["messages"])])

    async def test_unsettled_tool_frontier_keeps_completed_returns_and_blocks_unknown_replay(self):
        read = ToolCallPart("read_file", {"path": "a.txt"}, tool_call_id="read")
        write = ToolCallPart("write_file", {"path": "a.txt", "content": "new"}, tool_call_id="write")
        delete = ToolCallPart("delete_memory_file", {"path": "memory/a.md", "expected_version": "old"},
                              tool_call_id="delete")
        cancel = ToolCallPart("cancel_task", {"job_id": str(uuid4())}, tool_call_id="cancel")
        dynamic = ToolCallPart("mcp_demo__work", {"report": True}, tool_call_id="mcp")
        frontier = [
            ModelRequest(parts=[UserPromptPart("修改")], run_id="turn"),
            ModelResponse(parts=[read, write, delete, cancel, dynamic], run_id="turn"),
        ]
        read_return = ModelMessagesTypeAdapter.dump_json([
            ModelRequest(parts=[ToolReturnPart("read_file", {"content": "old"}, tool_call_id="read")]),
        ]).decode()
        pool = AsyncMock()
        pool.fetchrow.return_value = {
            "frontier": ModelMessagesTypeAdapter.dump_json(frontier).decode(),
            "settled": None,
            "effects": json.dumps({
                "read": {"status": "completed", "return": read_return},
                "write": {"status": "started"}, "delete": {"status": "started"}, "cancel": {"status": "started"},
                "mcp": {"status": "started"},
            }),
        }
        store = RecoveryStore(pool, "session", "turn", 2)
        restored = await store.restore()
        self.assertEqual(restored[-1].parts[0].content, {"content": "old"})
        self.assertEqual([p.content["error"] for p in restored[-1].parts[1:]], [UNKNOWN_RESULT] * 4)
        store.tool_return = AsyncMock()
        handler = AsyncMock()
        for call in (write, delete, cancel, dynamic):
            denied = await RecoveryEffects(store).wrap_tool_execute(
                None, call=call, tool_def=None, args=call.args_as_dict(), handler=handler)
            self.assertEqual(denied["error"], UNKNOWN_RESULT)
        handler.assert_not_awaited()
