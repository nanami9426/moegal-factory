"""Exercise both public chat transports. Opt in to a deployed runtime with MOEGAL_TEST_LIVE_SANDBOX=1."""
import asyncio
import json
import os
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from pydantic_ai import Agent, Conversation
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from moegal_factory.app import app, filesystem_client
from tests.services import live_cloud_settings
from moegal_factory.harness.run import ChatRun
from moegal_factory.harness.shell import Execution, ShellTurn
from moegal_factory.harness.tools import prepare_tools
from moegal_factory.models.catalog import ModelOption
from tests.services import test_services


def reply(messages, _info):
    part = messages[-1].parts[-1]
    if isinstance(part, UserPromptPart):
        if part.content == "hello":
            return ModelResponse(parts=[TextPart("hello")])
        if part.content == "write":
            return ModelResponse(parts=[ToolCallPart("write_file", {
                "path": "result.txt", "content": "from-file-tool", "expected_version": None,
            })])
        if part.content == "reopen":
            return ModelResponse(parts=[ToolCallPart("run_command", {"command": "cat result.txt"})])
        return ModelResponse(parts=[TextPart("先执行验证命令。"),
                                    ToolCallPart("run_command", {"command": "echo verified | tee result.txt"})])
    if part.tool_name == "write_file":
        return ModelResponse(parts=[TextPart(part.model_response_object()["path"])])
    return ModelResponse(parts=[TextPart(part.model_response_object()["stdout"].strip())])


async def stream(messages, info):
    for part in reply(messages, info).parts:
        if isinstance(part, ToolCallPart):
            yield {0: DeltaToolCall(name=part.tool_name, json_args=json.dumps(part.args), tool_call_id=part.tool_call_id)}
        else:
            yield part.content


class SandboxChatTests(unittest.IsolatedAsyncioTestCase):
    async def test_image_read_uses_live_turn_without_text_command(self):
        from tests.test_images import png
        from filesystem_service.contracts import WorkspaceError

        raw = png()
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(200, content=raw)

        async with httpx.AsyncClient(base_url="http://node", transport=httpx.MockTransport(respond)) as client:
            turn = ShellTurn(client, str(uuid4()), None, [], AsyncMock())
            with self.assertRaises(WorkspaceError):
                await turn.read_image("render.png")
            self.assertEqual(requests, [])
            turn.started = True
            self.assertEqual(await turn.read_image("render.png"), raw)
            self.assertEqual(requests[0].method, "GET")
            self.assertEqual(requests[0].url.path, turn.path + "/image")
            self.assertEqual(requests[0].url.params["path"], "render.png")

    async def test_only_retries_conflicts_that_precede_command_admission(self):
        for retryable in (False, True):
            with self.subTest(retryable=retryable):
                requests = []

                def respond(request):
                    requests.append(request)
                    if len(requests) == 1:
                        return httpx.Response(409, json={"detail": "名额已满" if retryable else "命令已提交"},
                                              headers={"Retry-After": "1"} if retryable else {})
                    return httpx.Response(200, json={"status": "completed", "stdout": "ok", "exit_code": 0})

                async with httpx.AsyncClient(base_url="http://node", transport=httpx.MockTransport(respond)) as client:
                    turn = ShellTurn(client, str(uuid4()), None, [], AsyncMock())
                    result = await turn.execute("echo ok")
                if retryable:
                    self.assertEqual(result["stdout"], "ok")
                    self.assertEqual(len(requests), 2)
                    self.assertEqual(requests[0].url, requests[1].url)
                    self.assertEqual(requests[0].content, requests[1].content)
                else:
                    self.assertEqual(result["stderr"], "命令已提交")
                    self.assertEqual(len(requests), 1)
                self.assertEqual(len(turn.executions), 1)

    async def test_finishes_from_saved_output_without_running_the_command_twice(self):
        intro = "我先查看工作区里的内容。"
        answer = "工作区里有 README.md。"
        notice = "模型已从 模型 A 切换到 DeepSeek · deepseek-flash。"
        def check_inputs(messages):
            prompts = [part.content for message in messages for part in message.parts if isinstance(part, UserPromptPart) and isinstance(part.content, str) and not part.content.startswith("<system>")]
            self.assertEqual(prompts, ["你好", "列出文件", notice])

        allow_answer = False
        failures = 0

        async def broken_stream(messages, info):
            nonlocal failures
            check_inputs(messages)
            returned = next((p for m in reversed(messages) for p in m.parts
                             if isinstance(p, ToolReturnPart) and p.tool_name == "run_command"), None)
            if returned is not None:
                self.assertIn("run_command", {tool.name for tool in info.function_tools})
                self.assertEqual(returned.content["stdout"], "README.md\n")
                if not allow_answer or failures == 0:
                    failures += 1
                    raise UnexpectedModelBehavior("invalid upstream stream")
                yield answer
                return
            yield intro
            yield {0: DeltaToolCall(name="run_command", tool_call_id="list1",
                                    json_args=json.dumps({"command": "ls", "description": "查看工作区文件"}))}

        def finish(messages, info):
            if messages[-1].parts[-1].content == "你好":
                return ModelResponse(parts=[TextPart("你好")])
            self.fail("流式恢复不应退回到只回答已有命令的同步请求")

        sandbox_calls = []
        def sandbox(req):
            if req.method == "PUT":
                sandbox_calls.append(req.url.path)
                return httpx.Response(200, json=dict(status="completed", stdout="README.md\n", exit_code=0))
            return httpx.Response(204)

        await self.enterAsyncContext(test_services())
        agent = Agent(FunctionModel(finish, stream_function=broken_stream))
        self.enterContext(patch("moegal_factory.app.create_provider"))
        self.enterContext(patch("moegal_factory.app.create_agent", return_value=agent))
        self.enterContext(patch("moegal_factory.app.create_title_agent", return_value=Agent(FunctionModel(
            lambda messages, info: ModelResponse(parts=[TextPart("文件列表")])))))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        app.state.sessions.sandbox = await self.enterAsyncContext(httpx.AsyncClient(
            base_url="http://sandbox.test", transport=httpx.MockTransport(sandbox)))
        client = await self.enterAsyncContext(httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app)))
        (await client.post("/auth/register", json={"username": "tester", "password": "test-password"})).raise_for_status()
        for manual_retry in (False, True):
            with patch("moegal_factory.chat.routes.select_model", return_value=(ModelOption(id="a", name="模型 A"), None)):
                first = (await client.post("/chat", json={"message": "你好", "model": "a"})).raise_for_status()
            path, tid = "/sessions/" + first.json()["session_id"], str(uuid4())
            endpoint = path + "/turns/" + tid
            allow_answer = not manual_retry
            failures = 0
            (await client.put(endpoint, json={"message": "列出文件"})).raise_for_status()
            await client.get(path + "/events")
            if manual_retry:
                failed = (await client.get(path)).json()["turns"][-1]
                self.assertEqual(failed["status"], "failed")
                self.assertEqual(failed["error"], "upstream_retry_exhausted")
                self.assertEqual(failures, 3)
                self.assertEqual(failed["executions"][0]["preamble"], intro)
                self.assertGreater(await app.state.sessions.workspaces.pool.fetchval(
                    "SELECT count(*) FROM moegal_run_checkpoints WHERE turn_id=$1", tid), 0)
                allow_answer = True
                (await client.put(endpoint, json={"message": "列出文件", "attempt": 2})).raise_for_status()
                await client.get(path + "/events")
            turn = (await client.get(path)).json()["turns"][-1]
            self.assertEqual(turn["switched_from"]["id"], "a")
            self.assertEqual((turn["id"], turn["user"], turn["assistant"], turn["status"]), (tid, "列出文件", answer, "completed"))
            card, = turn["executions"]
            self.assertEqual(await app.state.sessions.workspaces.pool.fetchval(
                "SELECT count(*) FROM moegal_run_checkpoints WHERE turn_id=$1", tid), 0)
            self.assertEqual((card["preamble"], card["description"], card["stdout"]), (intro, "查看工作区文件", "README.md\n"))
        self.assertEqual(len(sandbox_calls), 2)

    async def test_retry_preserves_previous_command_without_contacting_the_service(self):
        previous = Execution(id=str(uuid4()), command="echo 1 >> result", status="completed", exit_code=0)
        client = AsyncMock()
        async with prepare_tools(files=None, sandbox=client, owner=str(uuid4()), executions=[previous]) as toolsets:
            tool = toolsets[0].tools["run_command"].function
            self.assertEqual((await tool(previous.command))["exit_code"], 0)
            self.assertEqual((await tool("other command"))["status"], "interrupted")
        client.put.assert_not_called()
        client.delete.assert_not_called()

    async def test_cancelled_reply_releases_the_started_sandbox(self):
        async def consume_stream(run):
            async with run.stream("run", Conversation(), str(uuid4())) as events:
                async for _ in events:
                    pass

        for streaming in (False, True):
            with self.subTest(streaming=streaming):
                started = asyncio.Event()
                requests = []

                async def sandbox(request):
                    requests.append(request)
                    if request.method == "PUT":
                        started.set()
                        await asyncio.Event().wait()
                    return httpx.Response(204)

                async with httpx.AsyncClient(base_url="http://sandbox.test", transport=httpx.MockTransport(sandbox)) as client:
                    owner = str(uuid4())
                    tools = prepare_tools(files=None, sandbox=client, owner=owner, executions=[])
                    agent = Agent(FunctionModel(reply, stream_function=stream))
                    run = ChatRun(agent, owner, str(uuid4()), None, ModelOption(id="test", name="Test"), None, tools)
                    task = asyncio.create_task(consume_stream(run) if streaming else run.reply("run", Conversation()))
                    try:
                        await asyncio.wait_for(started.wait(), timeout=5)
                    finally:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await asyncio.wait_for(task, timeout=5)
                self.assertEqual([r.method for r in requests], ["PUT", "DELETE"])
                self.assertEqual(requests[1].url.path, requests[0].url.path.split("/commands/")[0])

    async def test_authenticated_chat_and_stream_history(self):
        live = live_cloud_settings() if os.environ.get("MOEGAL_TEST_LIVE_SANDBOX") == "1" else None
        requests = []
        def responder(request):
            requests.append(request)
            if request.method == "DELETE":
                return httpx.Response(204)
            return httpx.Response(200, json=dict(stdout="verified\n", stderr="", exit_code=0,
                                                 status="completed", truncated=False))
        await self.enterAsyncContext(test_services())
        self.enterContext(patch("moegal_factory.app.create_provider"))
        self.enterContext(patch("moegal_factory.app.create_agent", return_value=Agent(FunctionModel(reply, stream_function=stream))))
        self.enterContext(patch("moegal_factory.app.create_title_agent", return_value=Agent(FunctionModel(
            lambda messages, info: ModelResponse(parts=[TextPart("Test")])))))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        manager = app.state.sessions
        if live:
            app.state.workspaces.client = await self.enterAsyncContext(filesystem_client(live.filesystem))
            manager.sandbox = await self.enterAsyncContext(filesystem_client(live.sandbox))
        else:
            manager.sandbox = await self.enterAsyncContext(httpx.AsyncClient(
                base_url="http://sandbox.test", transport=httpx.MockTransport(responder)))
        a, b = [await self.enterAsyncContext(httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app)))
                for _ in range(2)]
        self.assertEqual((await a.post("/chat", json={"message":"run"})).status_code, 401)
        for client in (a, b):
            (await client.post("/auth/register", json={"username":uuid4().hex[:12], "password":"integration-test"})).raise_for_status()
        (await a.post("/chat", json={"message":"hello"})).raise_for_status()
        self.assertEqual(requests, [])
        if live:
            # 不依赖先运行命令来建目录。先从文件网关写入，再启动沙箱。
            created = (await a.post("/chat", json={"message": "write"})).raise_for_status().json()
            try:
                self.assertEqual(created["reply"], "result.txt")
                response = await a.post("/chat", json={"message": "reopen", "session_id": created["session_id"]})
                self.assertEqual(response.raise_for_status().json()["reply"], "from-file-tool")
            finally:
                (await a.delete("/sessions/" + created["session_id"])).raise_for_status()
        simple = (await a.post("/chat", json={"message":"run"})).json()
        ordinary = "/sessions/" + simple["session_id"]
        try:
            self.assertEqual(simple["reply"], "verified")
            history = (await a.get(ordinary)).json()
            self.assertEqual(history["turns"][0]["executions"][0]["exit_code"], 0)
            self.assertEqual(history["turns"][0]["executions"][0]["preamble"], "先执行验证命令。")
            if live:
                file = await a.get(ordinary + "/file", params={"path": "result.txt"})
                self.assertEqual(file.raise_for_status().json()["content"], "verified\n")
                # 第二轮使用新的容器，仅从上一轮目录读取。
                response = await a.post("/chat", json={"message": "reopen", "session_id": simple["session_id"]})
                self.assertEqual(response.raise_for_status().json()["reply"], "verified")
        finally:
            (await a.delete(ordinary)).raise_for_status()
        project = (await a.post("/workspaces", json={"name":"sandbox integration"})).json()["id"]
        try:
            self.assertEqual((await b.post("/chat", json={"message":"run","workspace_id":project})).status_code,404)
            session = "/sessions/" + str(uuid4())
            body = {"message":"run","create_session":True,"workspace_id":project}
            (await a.put(session + "/turns/" + str(uuid4()), json=body)).raise_for_status()
            events = await a.get(session+"/events")
            self.assertIn("verified", events.text)
            history = (await a.get(session)).json()
            self.assertEqual(history["turns"][0]["executions"][0]["stdout"], "verified\n")
            self.assertEqual(history["turns"][0]["executions"][0]["preamble"], "先执行验证命令。")
            self.assertEqual(history["turns"][0]["assistant"], "verified")
            self.assertEqual((await b.get(session)).status_code, 404)
            if live:
                data = (await a.get(f"/workspaces/{project}/file", params={"path":"result.txt"})).json()
                self.assertEqual(data["content"], "verified\n")
            else:
                puts = [json.loads(r.content) for r in requests if r.method == "PUT"]
                self.assertEqual([r["project"] for r in puts], [None, project])
        finally:
            (await a.delete("/workspaces/" + project)).raise_for_status()
