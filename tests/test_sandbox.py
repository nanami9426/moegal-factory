"""Exercise both public chat transports. Opt in to a deployed runtime with MOEGAL_TEST_LIVE_SANDBOX=1."""
import asyncio
import json
import os
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from pydantic_ai import Agent, Conversation
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from moegal_factory.app import app, filesystem_client
from moegal_factory.config import Settings
from moegal_factory.harness.run import ChatRun
from moegal_factory.harness.shell import Execution
from moegal_factory.harness.tools import prepare_tools
from tests.services import test_services


def reply(messages, _info):
    part = messages[-1].parts[-1]
    if isinstance(part, UserPromptPart):
        if part.content == "hello":
            return ModelResponse(parts=[TextPart("hello")])
        return ModelResponse(parts=[ToolCallPart("run_command", {"command": "echo verified | tee result.txt"})])
    return ModelResponse(parts=[TextPart(part.model_response_object()["stdout"].strip())])


async def stream(messages, info):
    part = reply(messages, info).parts[0]
    if isinstance(part, ToolCallPart):
        yield {0: DeltaToolCall(name=part.tool_name, json_args=json.dumps(part.args), tool_call_id=part.tool_call_id)}
    else:
        yield part.content


class SandboxChatTests(unittest.IsolatedAsyncioTestCase):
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
                    run = ChatRun(agent, owner, str(uuid4()), None, None, tools)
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
        live = Settings.load() if os.environ.get("MOEGAL_TEST_LIVE_SANDBOX") == "1" else None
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
        simple = (await a.post("/chat", json={"message":"run"})).json()
        self.assertEqual(simple["reply"], "verified")
        history = (await a.get("/sessions/" + simple["session_id"])).json()
        self.assertEqual(history["turns"][0]["executions"][0]["exit_code"], 0)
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
            self.assertEqual((await b.get(session)).status_code, 404)
            if live:
                data = (await a.get(f"/workspaces/{project}/file", params={"path":"result.txt"})).json()
                self.assertEqual(data["content"], "verified\n")
            else:
                puts = [json.loads(r.content) for r in requests if r.method == "PUT"]
                self.assertEqual([r["project"] for r in puts], [None, project])
        finally:
            (await a.delete("/workspaces/" + project)).raise_for_status()
