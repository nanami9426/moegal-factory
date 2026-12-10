"""验证项目记忆按需加载，不改变同一会话的上游缓存前缀。"""

import json
import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx
import httpx2
from pydantic_ai import Agent, Conversation
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.deepseek import DeepSeekProvider

from filesystem_service.app import create_app
from moegal_factory.harness.compaction import ContextCompaction
from moegal_factory.harness.run import ChatRun
from moegal_factory.harness.tools import prepare_tools
from moegal_factory.models.catalog import ModelOption
from moegal_factory.workspaces.client import WorkspaceFiles


class MemoryContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_memory_content_only_enters_wire_after_requested_read(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        fs = create_app(root, "test-service")
        await self.enterAsyncContext(fs.router.lifespan_context(fs))
        file_requests: list[tuple[str, str]] = []

        async def record_file_request(request: httpx.Request) -> None:
            file_requests.append((request.method, str(request.url)))

        fs_client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=fs), base_url="http://files.test",
            headers={"Authorization": "Bearer test-service"}, event_hooks={"request": [record_file_request]},
        ))
        owner, project = str(uuid4()), uuid4()
        body = f"/workspaces/{owner}/{project}"
        (await fs_client.put(body)).raise_for_status()
        files = WorkspaceFiles(fs_client, owner, project)
        path = "memory/MEMORY.md"
        old_content, new_content = "OLD-MEMORY-UNIQUE", "NEW-MEMORY-UNIQUE"
        written = await files.write_file(path, old_content, None)
        file_requests.clear()

        requests = []

        def upstream(request: httpx2.Request) -> httpx2.Response:
            data = json.loads(request.content)
            requests.append(data)
            last = data["messages"][-1]
            if last.get("content") == "主动读取":
                message = {"role": "assistant", "content": None, "reasoning_content": "",
                           "tool_calls": [{"id": "memory-read", "type": "function", "function": {
                               "name": "read_file", "arguments": json.dumps({"path": path}),
                           }}]}
                finish = "tool_calls"
            elif str(last.get("content", "")).startswith("第一问："):
                message, finish = {"role": "assistant", "content": "已有任务结果。" * 300}, "stop"
            else:
                message, finish = {"role": "assistant", "content": "收到"}, "stop"
            return httpx2.Response(200, json={
                "id": str(len(requests)), "object": "chat.completion", "created": 1, "model": "deepseek-flash",
                "choices": [{"index": 0, "finish_reason": finish, "message": message}],
            })

        async with httpx2.AsyncClient(transport=httpx2.MockTransport(upstream)) as client:
            agent = Agent(OpenAIChatModel("deepseek-flash", provider=DeepSeekProvider(api_key="mock", http_client=client)))
            session_id = str(uuid4())

            def run(project_files: WorkspaceFiles | None) -> ChatRun:
                return ChatRun(
                    agent, owner, session_id, None, ModelOption(id="deepseek-flash", name="Flash"), project_files,
                    prepare_tools(files=project_files, sandbox=None, owner=owner, executions=[], session_id=session_id),
                    local_time=datetime(2026, 12, 10, tzinfo=UTC),
                )

            first = await run(files).reply("第一问：" + "已有任务背景。" * 300, Conversation())
            self.assertEqual(file_requests, [])
            self.assertNotIn(old_content, json.dumps(requests[0], ensure_ascii=False))
            self.assertIn("memory/MEMORY.md", json.dumps(requests[0], ensure_ascii=False))

            await files.write_file(path, new_content, written.version)
            file_requests.clear()
            second = await run(files).reply("第二问", first.conversation)
            self.assertEqual(file_requests, [])
            self.assertEqual(requests[0]["tools"], requests[1]["tools"])
            self.assertEqual(requests[0]["messages"], requests[1]["messages"][:len(requests[0]["messages"])])
            self.assertNotIn(new_content, json.dumps(requests[1], ensure_ascii=False))

            await run(files).reply("主动读取", second.conversation)
            self.assertEqual(len(file_requests), 1)
            self.assertEqual(file_requests[0][0], "GET")
            self.assertNotIn(new_content, json.dumps(requests[2], ensure_ascii=False))
            self.assertIn(new_content, json.dumps(requests[3], ensure_ascii=False))
            self.assertEqual(requests[1]["messages"], requests[2]["messages"][:len(requests[1]["messages"])])
            self.assertEqual(requests[1]["tools"], requests[3]["tools"])

            count = len(file_requests)
            await run(None).reply("普通聊天", Conversation())
            self.assertEqual(len(file_requests), count)
            self.assertNotIn("memory/MEMORY.md", json.dumps(requests[-1], ensure_ascii=False))
            self.assertFalse(requests[-1].get("tools"))

            # 压缩尚未主动读取记忆的历史，也不会让最新正文自动进入上游。
            compaction = ContextCompaction(ModelOption(id="deepseek-flash", name="Flash"), session_id)
            calls_before = len(requests)
            await compaction.reduce(second.conversation.messages, agent.model, "manual")
            self.assertIsNotNone(compaction.stats)
            self.assertGreater(len(requests), calls_before)
            self.assertEqual(len(file_requests), count)
            self.assertNotIn(new_content, json.dumps(requests[-1], ensure_ascii=False))
