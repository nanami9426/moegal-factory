"""在回环地址运行真实 Streamable HTTP 服务，核对认证、工具发现和后台调用。"""

import asyncio
import os
import socket
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import uvicorn
from fastmcp import Context, FastMCP
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from pydantic import SecretStr
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from moegal_factory.chat.jobs import RunJobs
from moegal_factory.harness.tools import prepare_tools
from moegal_factory.jobs.executors import JobRequest
from moegal_factory.mcp.client import execute_background
from moegal_factory.mcp.config import MCPConfig, MCPServerConfig
from moegal_factory.workspaces.client import WorkspaceFiles
from moegal_factory.workspaces.uploads import Uploads

TOKEN = "test-only-mcp-token"


class MCPHttpTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.enterContext(patch.dict(os.environ, NO_PROXY="127.0.0.1", no_proxy="127.0.0.1"))
        self.calls: list[str] = []
        verifier = StaticTokenVerifier(tokens={TOKEN: {"client_id": "factory-tests"}})
        service = FastMCP("test", auth=verifier)

        @service.tool
        def peek(text: str) -> dict:
            """返回输入。"""
            self.calls.append("peek")
            return {"echoed": text}

        @service.tool
        async def count(ctx: Context, text: str) -> dict:
            """统计字符数。"""
            self.calls.append("count")
            await ctx.report_progress(1, 2, "统计")
            # 与 Factory 文件声明同名的业务字段不具有本机文件访问权限。
            return {"outputs": len(text)}

        sock = self.enterContext(socket.socket())
        sock.bind(("127.0.0.1", 0))
        app = service.http_app(path="/mcp", stateless_http=True)
        server = uvicorn.Server(uvicorn.Config(app, log_config=None, log_level="error", ws="none"))
        task = asyncio.create_task(server.serve(sockets=[sock]))

        async def stop_server() -> None:
            server.should_exit = True
            await asyncio.wait_for(task, 5)

        self.stop_server = stop_server
        self.addAsyncCleanup(stop_server)
        async with asyncio.timeout(5):
            while not server.started:
                await asyncio.sleep(0.01)
        self.server = MCPServerConfig(
            transport="streamable_http", environment="sandbox", token=SecretStr(TOKEN),
            url=f"http://127.0.0.1:{sock.getsockname()[1]}/mcp", background_tools=("count",),
            timeout_seconds=5, connect_timeout_seconds=5,
        )
        self.files = WorkspaceFiles(None, str(uuid4()), uuid4(), kind="session")
        self.uploads = Mock(spec=Uploads)
        self.uploads.workspaces = Mock(
            for_task=AsyncMock(return_value=self.files), local_task=AsyncMock(side_effect=AssertionError),
        )

    async def test_agent_calls_short_tool_and_defers_long_tool_to_independent_http_session(self) -> None:
        jobs = Mock(spec=RunJobs)
        jobs.can_submit.side_effect = lambda kind: kind == "mcp.remote.count"
        job_id = str(uuid4())
        jobs.submit_task.return_value = {"id": job_id}

        async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            definitions = {tool.name: tool for tool in info.function_tools}
            self.assertIn("mcp_remote__peek", definitions)
            self.assertIn("后台任务", definitions["mcp_remote__count"].description)
            self.assertNotIn(TOKEN, repr((messages, definitions)))
            previous = messages[-1].parts[-1]
            if not isinstance(previous, ToolReturnPart):
                return ModelResponse(parts=[ToolCallPart("mcp_remote__peek", {"text": "模型"})])
            if previous.tool_name == "mcp_remote__peek":
                self.assertEqual(previous.content, {"echoed": "模型"})
                return ModelResponse(parts=[ToolCallPart("mcp_remote__count", {"text": "模型"})])
            self.assertEqual(previous.content, {"id": job_id})
            return ModelResponse(parts=[TextPart("已登记")])

        async with prepare_tools(
            files=self.files, sandbox=None, owner=self.files.owner, executions=[], jobs=jobs,
            uploads=self.uploads, mcp=MCPConfig(servers={"remote": self.server}),
        ) as tools:
            result = await Agent(FunctionModel(respond), toolsets=tools).run("处理")
        self.assertEqual(result.output, "已登记")
        self.assertEqual(self.calls, ["peek"])
        jobs.submit_task.assert_awaited_once()
        kind, parameters, description = jobs.submit_task.await_args.args
        self.assertEqual((kind, parameters), ("mcp.remote.count", {"text": "模型"}))
        job = JobRequest(
            job_id, self.files.owner, str(self.files.workspace_id), None, kind, description,
            {"workspace_task": {"parameters": parameters, **jobs.submit_task.await_args.kwargs}},
        )
        self.assertNotIn(TOKEN, repr(job))
        progress = Mock()
        reply = await execute_background(
            "remote", self.server, self.uploads, job, on_progress=progress, on_log=Mock(),
        )
        self.assertEqual(self.calls, ["peek", "count"])
        self.assertEqual(reply.result, {"data": {"outputs": 2}})
        self.assertEqual(reply.outputs, [])
        progress.assert_called_with(1, 2, "统计")
        self.uploads.workspaces.for_task.assert_awaited_once_with(job.owner, job.session_id, None, "sandbox")
        self.uploads.workspaces.local_task.assert_not_called()

    async def test_remote_shutdown_after_discovery_does_not_discard_agent_reply(self) -> None:
        """工具调用和连接清理都可能报错，仍要保留模型根据失败回执生成的回复。"""
        async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            previous = messages[-1].parts[-1]
            if not isinstance(previous, ToolReturnPart):
                self.assertIn("mcp_remote__peek", {tool.name for tool in info.function_tools})
                await self.stop_server()
                return ModelResponse(parts=[ToolCallPart("mcp_remote__peek", {"text": "模型"})])
            self.assertEqual(previous.tool_name, "mcp_remote__peek")
            self.assertIn("error", previous.content)
            self.assertNotIn(TOKEN, repr(previous.content))
            self.assertNotIn(self.server.url, repr(previous.content))
            return ModelResponse(parts=[TextPart("服务已离线，请先核对结果。")])

        with self.assertLogs("moegal_factory.mcp", level="WARNING") as warnings:
            async with prepare_tools(
                files=self.files, owner=self.files.owner, sandbox=None, executions=[],
                uploads=self.uploads, mcp=MCPConfig(servers={"remote": self.server}),
            ) as tools:
                result = await Agent(FunctionModel(respond), toolsets=tools).run("测试断线")
        self.assertEqual(result.output, "服务已离线，请先核对结果。")
        self.assertNotIn(TOKEN, str(warnings.output))
        self.assertEqual(self.calls, [])
        self.uploads.workspaces.local_task.assert_not_called()

    async def test_invalid_bearer_token_does_not_expose_remote_tools(self) -> None:
        self.server.token = SecretStr("wrong-test-token")

        async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            self.assertFalse(any(tool.name.startswith("mcp_") for tool in info.function_tools))
            return ModelResponse(parts=[TextPart("继续对话")])

        with self.assertLogs("moegal_factory.mcp.toolsets", level="WARNING") as warnings:
            async with prepare_tools(
                files=self.files, owner=self.files.owner, sandbox=None, executions=[],
                uploads=self.uploads, mcp=MCPConfig(servers={"remote": self.server}),
            ) as tools:
                result = await Agent(FunctionModel(respond), toolsets=tools).run("测试")
        self.assertEqual(result.output, "继续对话")
        self.assertNotIn("wrong-test-token", str(warnings.output))
        self.assertEqual(self.calls, [])
        self.uploads.workspaces.local_task.assert_not_called()
