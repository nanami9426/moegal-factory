"""从进程内 MCP 服务一直验证到两个上游协议的请求和轨迹指纹。"""

import json
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx2
from fastmcp import FastMCP
from fastmcp.client.transports import FastMCPTransport
from pydantic_ai import Conversation

from moegal_factory.chat.jobs import RunJobs
from moegal_factory.config import Model
from moegal_factory.harness.agent import create_agent, create_provider
from moegal_factory.harness.tools import prepare_tools
from moegal_factory.harness.trajectory import RunTrace, upstream_request
from moegal_factory.mcp.config import MCPConfig, MCPServerConfig
from moegal_factory.models.catalog import ModelCatalog
from moegal_factory.workspaces.client import WorkspaceFiles
from moegal_factory.workspaces.uploads import Uploads
from tests.responses import response_reply


def echo(text: str) -> str:
    return text


class MCPOrderTests(IsolatedAsyncioTestCase):
    async def test_tool_order_and_wire_prefix(self) -> None:
        for provider, model, history in (
            ("DeepSeek", "deepseek-flash", "messages"),
            ("OpenAI", "gpt-5.4", "input"),
        ):
            with self.subTest(provider=provider):
                await self.check_prefix(provider, model, history)

    async def check_prefix(self, provider: str, model: str, history: str) -> None:
        """分别改变工具顺序、配置顺序及可用集合，核对真实 SDK 发出的请求。

        Args:
            provider: 测试供应商名，决定所用的适配器。
            model: 上游模型 ID。
            history: 该协议承载对话消息的字段。
        """
        requests: list[dict] = []

        async def upstream(request: httpx2.Request) -> httpx2.Response:
            body = json.loads(request.content)
            requests.append(body)
            if request.url.path.endswith("/responses"):
                return response_reply(body)
            return httpx2.Response(200, json={
                "id": "answer", "object": "chat.completion", "created": 1, "model": model,
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "完成"}}],
            })

        client = await self.enterAsyncContext(httpx2.AsyncClient(
            transport=httpx2.MockTransport(upstream), event_hooks={"request": [upstream_request]},
        ))
        settings = Model(default_model=f"{provider}::{model}", **{
            provider: {"base_url": "https://offline.test/v1", "api_key": "mock"},
        })
        adapter = create_provider(provider, settings.providers[provider], client)
        agent = create_agent(ModelCatalog(settings, {provider: adapter}))
        files = WorkspaceFiles(None, str(uuid4()), uuid4(), kind="session")
        jobs = Mock(spec=RunJobs)
        jobs.can_submit.return_value = True
        server = MCPServerConfig(
            environment="sandbox", transport="streamable_http", url="https://offline.test/mcp",
            background_tools=("bake",),
        )
        conversation = Conversation()
        fingerprints = []
        # 大小写刻意交错，验证按原名排序。每轮重新发现，不沿用上一轮的声明。
        for servers, names in (
            ((), ()),
            (("Zoo", "art"), ("Render", "bake")),
            (("Zoo", "art"), ("bake", "Render")),
            (("art", "Zoo"), ("bake", "Render")),
            (("art", "Zoo"), ("Render",)),
        ):
            service = FastMCP("offline")
            for name in names:
                service.tool(echo, name=name)
            config = MCPConfig(servers={name: server for name in servers})
            trace = RunTrace(Mock(), str(files.workspace_id), str(uuid4()))
            with patch(
                "moegal_factory.mcp.client.StreamableHttpTransport",
                side_effect=lambda **_: FastMCPTransport(service),
            ):
                async with prepare_tools(
                    files=files, owner=files.owner, sandbox=None, executions=[], jobs=jobs,
                    uploads=Mock(spec=Uploads), mcp=config,
                ) as tools:
                    result = await agent.run("继续", conversation=conversation, toolsets=tools, capabilities=[trace])
            conversation = result.conversation
            fingerprints.append(trace.model_call.header["tool_schema_hash"])

        baseline, first, reversed_tools, reversed_servers, removed = requests
        for prior, current in ((first, reversed_tools), (reversed_tools, reversed_servers)):
            self.assertEqual(current["tools"], prior["tools"])
            self.assertEqual(current.get("instructions"), prior.get("instructions"))
            self.assertEqual(current[history][:len(prior[history])], prior[history])
        self.assertEqual(len(set(fingerprints[1:4])), 1)
        self.assertNotEqual(fingerprints[3], fingerprints[4])

        def names_after_builtins(body: dict) -> list[str]:
            count = len(baseline["tools"])
            self.assertEqual(body["tools"][:count], baseline["tools"])
            return [t.get("function", t)["name"] for t in body["tools"][count:]]

        self.assertEqual(names_after_builtins(first), [
            "mcp_Zoo__Render", "mcp_Zoo__bake", "mcp_art__Render", "mcp_art__bake",
        ])
        self.assertEqual(names_after_builtins(removed), ["mcp_Zoo__Render", "mcp_art__Render"])
