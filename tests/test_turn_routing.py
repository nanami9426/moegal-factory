"""同一轮内从文件网关切换到前台沙箱。所有请求使用内存传输，不依赖实际沙箱。"""

import asyncio
import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import httpx
from pydantic_ai import ModelRetry

from filesystem_service.contracts import WorkspaceError
from moegal_factory.harness.shell import Execution
from moegal_factory.harness.tools import prepare_tools
from moegal_factory.workspaces.client import WorkspaceFiles
from moegal_factory.workspaces.uploads import Uploads


class TurnRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.owner, self.session, self.project = str(uuid4()), str(uuid4()), uuid4()
        self.gateway_calls: list[httpx.Request] = []
        self.sandbox_calls: list[httpx.Request] = []
        self.actions: list[dict] = []
        self.gateway = await self.enterAsyncContext(httpx.AsyncClient(
            base_url="http://files.test", transport=httpx.MockTransport(self.gateway_request),
        ))
        self.sandbox = await self.enterAsyncContext(httpx.AsyncClient(
            base_url="http://sandbox.test", transport=httpx.MockTransport(self.sandbox_request),
        ))
        self.files = WorkspaceFiles(self.gateway, self.owner, self.project)
        self.register = AsyncMock()
        self.ordinary = WorkspaceFiles(
            self.gateway, self.owner, UUID(self.session), kind="session", register=self.register,
        )

    def gateway_request(self, request: httpx.Request) -> httpx.Response:
        self.gateway_calls.append(request)
        if request.url.path.endswith("/files"):
            return httpx.Response(200, json=[{"name": "网关目录", "kind": "directory"}])
        if request.url.path.endswith("/file"):
            return httpx.Response(200, json={"path": "正文.md", "version": "v0", "content": "网关"})
        raise AssertionError(f"未预期的网关调用 {request.method} {request.url}")

    async def sandbox_request(self, request: httpx.Request) -> httpx.Response:
        self.sandbox_calls.append(request)
        if request.method == "DELETE":
            return httpx.Response(204)
        if request.method == "PUT":
            return httpx.Response(200, json={"status": "completed", "exit_code": 0})
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.extensions["timeout"]["read"], 45)
        body = json.loads(request.content)
        self.actions.append(body)
        path = body["path"]
        results = {
            "list_directory": [{"name": "沙箱目录", "kind": "directory"}],
            "read_file": {"path": path, "version": "v1", "content": "沙箱"},
            "write_file": {"path": path, "version": "v2"},
            "file_info": {
                "name": "正文.md", "path": path, "kind": "file", "role": "regular", "size": 12,
                "modified_at": "2026-01-02T00:00:00Z", "media_type": "text/markdown", "version": "info",
                "permissions": dict(download=True, create=False, copy=True, rename=True, move=True, delete=True),
            },
            "read_binary": {"hex": "00ff"}, "manage_file": {}, "delete_memory_file": {},
        }
        return httpx.Response(200, json=results[body["action"]])

    async def test_project_routes_every_action_but_does_not_change_other_tools_or_the_web_client(self) -> None:
        options = dict(files=self.files, sandbox=self.sandbox, owner=self.owner, session_id=self.session)
        async with prepare_tools(**options, executions=[]) as groups:
            tools = {name: tool.function for group in groups for name, tool in group.tools.items()}
            self.assertEqual((await tools["read_file"]("正文.md")).content, "网关")
            await tools["run_command"]("pwd")
            self.assertEqual((await tools["list_directory"]())[0].name, "沙箱目录")
            self.assertEqual((await tools["read_file"]("正文.md")).content, "沙箱")
            self.assertEqual((await tools["write_file"]("角色/设定.md", "测试", None)).version, "v2")
            self.assertEqual((await tools["file_info"]("正文.md")).version, "info")
            self.assertEqual((await tools["read_binary"]("头模.glb", 7, 2))["hex"], "00ff")
            await tools["manage_file"]("rename", "正文.md", "旧版.md", "info")
            await tools["delete_memory_file"]("memory/旧规范.md", "v1")
            with self.assertRaises(ModelRetry):
                await tools["file_info"]("user_upload/原件.glb")
            with self.assertRaises(ModelRetry):
                await tools["read_binary"]("user_upload/原件.glb")
            with self.assertRaises(ModelRetry):
                await tools["manage_file"]("mkdir", "memory/目录")
            self.assertEqual(len(self.gateway_calls), 1)
            # 同项目的面板与另一轮工具不继承前台沙箱或绕过网关租约。
            self.assertEqual((await self.files.read_file("正文.md")).content, "网关")
            async with prepare_tools(**options, executions=[]) as other:
                self.assertEqual((await other[0].tools["list_directory"].function())[0].name, "网关目录")
        self.assertEqual(len(self.gateway_calls), 3)
        self.assertEqual([action["action"] for action in self.actions], [
            "list_directory", "read_file", "write_file", "file_info", "read_binary", "manage_file", "delete_memory_file",
        ])
        self.assertIsNone(self.actions[2]["expected_version"])
        self.assertEqual(self.actions[2]["content"], "测试")
        self.assertEqual((self.actions[4]["offset"], self.actions[4]["length"]), (7, 2))
        self.assertEqual(self.actions[5]["operation"]["expected_version"], "info")
        self.assertEqual(self.actions[6]["expected_version"], "v1")
        prefix = self.sandbox_calls[0].url.path.split("/commands/")[0]
        self.assertEqual(self.sandbox_calls[-1].url.path, prefix)
        self.assertTrue(all(call.url.path == prefix + "/files" for call in self.sandbox_calls[1:-1]))
        for body in self.actions:
            self.assertEqual((body["project"], body["session"]), (str(self.project), self.session))
        with self.assertRaises(ModelRetry):
            await tools["write_file"]("迟到.md", "不要写入", None)
        self.assertEqual(len(self.gateway_calls), 3)

    async def test_session_protects_memory_and_requires_matching_upload_id_without_gateway_put(self) -> None:
        db = MagicMock()
        db.fetchval = AsyncMock(return_value="头模.glb")
        pool = MagicMock()
        pool.acquire.return_value.__aenter__.return_value = db
        uploads = Uploads(SimpleNamespace(pool=pool))
        async with prepare_tools(
            files=self.ordinary, sandbox=self.sandbox, owner=self.owner, session_id=self.session,
            executions=[], uploads=uploads,
        ) as groups:
            tools = {name: tool.function for group in groups for name, tool in group.tools.items()}
            self.assertNotIn("delete_memory_file", tools)
            await tools["run_command"]("pwd")
            await tools["write_file"]("设定/正文.md", "测试", None)
            manage = tools["manage_file"]
            await manage("mkdir", "模型")
            item = uuid4()
            source = "user_upload/头模.glb"
            for task in (
                tools["read_file"]("Memory/MEMORY.md"), tools["write_file"]("USER_UPLOAD/a", "覆盖", None),
                manage("mkdir", "memory"),
                tools["read_binary"](source), manage("copy", source, "模型/头模.glb"),
                manage("copy", "user_upload/另一个.glb", "模型/头模.glb", upload_id=item),
                manage("copy", source, "memory/头模.glb", upload_id=item),
            ):
                with self.assertRaises(ModelRetry) as retry:
                    await task
                self.assertNotRegex(str(retry.exception), r"(?i)记忆|memory")
            await manage("copy", source, "模型/头模.glb", upload_id=item)
            self.assertEqual(db.fetchval.call_args.args[1:], (
                self.owner, str(item), "session", self.session, "sandbox",
            ))
        self.register.assert_awaited_once()
        self.assertFalse(self.gateway_calls)
        self.assertEqual(len(self.actions), 3)
        for body in self.actions:
            self.assertEqual((body["project"], body["session"]), (None, self.session))
        copy = self.actions[-1]
        self.assertEqual(copy["operation"]["path"], copy["path"])
        self.assertEqual(copy["operation"]["destination"], "模型/头模.glb")
        self.assertNotIn(str(item), str(copy))

    async def test_concurrent_tools_wait_for_command_and_each_other(self) -> None:
        events: list[str] = []

        async def respond(request: httpx.Request) -> httpx.Response:
            events.append("start " + request.method)
            await asyncio.sleep(0)
            events.append("end " + request.method)
            return await self.sandbox_request(request)

        async with (
            httpx.AsyncClient(base_url="http://sandbox.test", transport=httpx.MockTransport(respond)) as sandbox,
            prepare_tools(files=self.files, sandbox=sandbox, owner=self.owner, executions=[]) as groups,
        ):
            tools = {name: tool for group in groups for name, tool in group.tools.items()}
            self.assertTrue(all(tool.sequential for tool in tools.values()))
            await asyncio.gather(
                tools["run_command"].function("pwd"),
                tools["write_file"].function("正文.md", "新的内容", None),
                tools["read_file"].function("正文.md"),
            )
            self.assertEqual(events, [
                "start PUT", "end PUT", "start POST", "end POST", "start POST", "end POST",
            ])
        self.assertFalse(self.gateway_calls)

    async def test_failed_command_lease_loss_and_malformed_data_never_retry_on_gateway(self) -> None:
        for mode in ("command", "expired", "busy", "network", "invalid"):
            calls = []

            async def respond(request: httpx.Request) -> httpx.Response:
                if mode == "command" and request.method == "PUT":
                    return httpx.Response(503)
                if request.method != "POST":
                    return await self.sandbox_request(request)
                calls.append(request)
                if mode == "network":
                    raise httpx.ReadTimeout("timeout")
                if mode == "invalid":
                    return httpx.Response(200, json={"error": "bad"})
                return httpx.Response(410 if mode == "expired" else 409, json={"detail": "租约不可用。"})

            with self.subTest(mode=mode):
                async with (
                    httpx.AsyncClient(base_url="http://sandbox.test", transport=httpx.MockTransport(respond)) as sandbox,
                    prepare_tools(files=self.ordinary, sandbox=sandbox, owner=self.owner, executions=[]) as groups,
                ):
                    tools = {name: tool.function for group in groups for name, tool in group.tools.items()}
                    await tools["run_command"]("pwd")
                    with self.assertRaises(ModelRetry) as error:
                        await tools["write_file"]("正文.md", "测试", None)
                    if mode in ("expired", "busy"):
                        self.assertIn("租约不可用", str(error.exception))
                    if mode == "expired":
                        with self.assertRaises(ModelRetry):
                            await tools["manage_file"]("mkdir", "再次操作")
                    self.assertEqual(len(calls), 0 if mode == "command" else 1)
                    self.assertFalse(self.gateway_calls)

    async def test_replayed_command_and_windows_do_not_redirect_files(self) -> None:
        previous = Execution(id=str(uuid4()), command="pwd", status="completed")
        async with prepare_tools(
            files=self.files, sandbox=self.sandbox, owner=self.owner, executions=[previous], resuming=True,
        ) as groups:
            await groups[1].tools["run_command"].function("pwd")
            self.assertEqual((await groups[0].tools["read_file"].function("正文.md")).content, "网关")
        windows = AsyncMock()
        windows.execute.return_value = {"status": "completed", "exit_code": 0}
        async with prepare_tools(
            files=replace(self.files, execution_environment="windows"), sandbox=self.sandbox,
            owner=self.owner, executions=[], environment="windows", windows=windows,
        ) as groups:
            await groups[1].tools["run_command"].function("pwd")
            self.assertEqual((await groups[0].tools["read_file"].function("正文.md")).content, "网关")
        self.assertEqual(len(self.gateway_calls), 2)
        self.assertFalse(self.sandbox_calls)

    async def test_rejects_mismatched_identity_or_location(self) -> None:
        for files in (
            replace(self.ordinary, owner=str(uuid4())), replace(self.ordinary, workspace_id=uuid4()),
            replace(self.ordinary, execution_environment="windows"),
        ):
            with self.assertRaises(WorkspaceError):
                async with prepare_tools(
                    files=files, sandbox=self.sandbox, owner=self.owner, executions=[], session_id=self.session,
                ):
                    self.fail("不应绑定到其他会话或位置。")
        self.assertFalse(self.gateway_calls or self.sandbox_calls)
