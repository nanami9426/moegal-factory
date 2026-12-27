"""通过带账号的 Harness 接口验证工作区文件管理，按需联调真实文件服务。"""

import os
from collections.abc import AsyncIterator
from unittest import skipUnless
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from filesystem_service.uploads import MAX_UPLOAD
from moegal_factory.app import app, filesystem_client
from tests.services import live_cloud_settings
from tests.test_images import png
from tests.test_workspaces import WorkspaceFixture


MODEL = b"glTF\x02\0\0\0" + bytes(range(256))
NAME = "角色 + 原型.glb"


def manage(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    """用真实工具检查模型头、取得管理版本并改名，最后核对磁盘上的文件。"""
    last = messages[-1].parts[-1]
    if isinstance(last, UserPromptPart):
        call = ToolCallPart("read_binary", {"path": NAME, "length": 4})
    elif last.tool_name == "read_binary":
        assert last.model_response_object()["hex"] == b"glTF".hex()
        call = ToolCallPart("file_info", {"path": NAME})
    elif last.tool_name == "file_info":
        call = ToolCallPart("manage_file", {
            "action": "rename", "path": NAME, "destination": "已检查.glb",
            "expected_version": last.model_response_object()["version"],
        })
    else:
        return ModelResponse(parts=[TextPart(last.model_response_object()["path"])])
    return ModelResponse(parts=[call])


class FileManagementTests(WorkspaceFixture):
    async def asyncSetUp(self) -> None:
        live = live_cloud_settings() if os.environ.get("MOEGAL_TEST_LIVE_SANDBOX") == "1" else None
        await super().asyncSetUp()
        if live:
            # 只在真实服务上使用一次性项目和会话。账号、会话与附件仍在独立测试库中。
            app.state.workspaces.client = await self.enterAsyncContext(filesystem_client(live.filesystem))
            app.state.sessions.sandbox = await self.enterAsyncContext(filesystem_client(live.sandbox))
            created = (await self.a.post("/workspaces", json={"name": "文件管理联调"})).raise_for_status()
            self.id = created.json()["id"]
            self.base = "/workspaces/" + self.id
            self.files = await app.state.workspaces.open(self.owner, UUID(self.id))
            self.addAsyncCleanup(self.a.delete, self.base)

    async def session(self, environment: str = "sandbox") -> str:
        (await self.a.put("/auth/execution-environment", json={"environment": environment})).raise_for_status()
        chat = (await self.a.post("/chat", json={"message": "工具"})).raise_for_status().json()
        base = "/sessions/" + chat["session_id"]
        self.addAsyncCleanup(self.a.delete, base)
        return base

    async def put_file(self, base: str, path: str, data: bytes) -> None:
        response = await self.a.post(base + "/files", params={"path": path, "size": len(data)}, content=data)
        self.assertEqual(response.status_code, 201, response.text)

    async def verify_transfer(self, url: str, data: bytes) -> str:
        head = (await self.a.head(url)).raise_for_status()
        self.assertEqual(head.content, b"")
        self.assertEqual(int(head.headers["Content-Length"]), len(data))
        self.assertEqual(head.headers["Accept-Ranges"], "bytes")
        version = head.headers["ETag"]
        partial = await self.a.get(url, headers={"Range": "bytes=1-4", "If-Range": version})
        self.assertEqual((partial.status_code, partial.content), (206, data[1:5]))
        self.assertEqual(partial.headers["Content-Range"], f"bytes 1-4/{len(data)}")
        changed = await self.a.get(url, headers={"Range": "bytes=-3", "If-Range": '"old"'})
        self.assertEqual((changed.status_code, changed.content), (200, data))
        self.assertIn("attachment", changed.headers["Content-Disposition"])
        invalid = await self.a.get(url, headers={"Range": f"bytes={len(data)}-"})
        self.assertEqual(invalid.status_code, 416)
        self.assertEqual(invalid.headers["Content-Range"], f"bytes */{len(data)}")
        self.assertEqual((await self.b.get(url)).status_code, 404)
        return version.strip('"')

    async def test_transfer_operations_and_image_preview(self) -> None:
        for environment in ("sandbox", "windows"):
            session = await self.session(environment)
            project = self.base
            if environment == "windows":
                local = await self.a.post("/workspaces", json={"name": "本机管理"})
                project = "/workspaces/" + local.raise_for_status().json()["id"]
            for base in (session, project):
                with self.subTest(location=environment, base=base):
                    await self.put_file(base, NAME, MODEL)
                    url = str(httpx.URL(base + "/download", params={"path": NAME}))
                    version = await self.verify_transfer(url, MODEL)
                    meta = (await self.a.get(base + "/file-info", params={"path": NAME})).raise_for_status().json()
                    self.assertEqual((meta["version"], meta["size"]), (version, len(MODEL)))
                    self.assertTrue(meta["permissions"]["copy"])
                    self.assertEqual((await self.a.get(base + "/files?details=true")).json(), [meta])
                    operations = base + "/file-operations"
                    create = {"action": "mkdir", "path": "头模"}
                    self.assertEqual((await self.b.post(operations, json=create)).status_code, 404)
                    (await self.a.post(operations, json=create)).raise_for_status()
                    move = {"action": "move", "path": NAME, "destination": "头模/head.glb"}
                    conflict = await self.a.post(operations, json={**move, "expected_version": "outdated"})
                    self.assertEqual(conflict.status_code, 409)
                    (await self.a.post(operations, json={**move, "expected_version": version})).raise_for_status()
                    self.assertEqual((await self.a.get(url)).status_code, 404)
                    await self.verify_transfer(base + "/download?path=头模/head.glb", MODEL)
                    await self.put_file(base, "头模/贴图.png", png("green"))
                    image = (await self.a.get(base + "/image?path=头模/贴图.png")).raise_for_status()
                    self.assertIn(image.headers["content-type"], {"image/jpeg", "image/png"})
                    self.assertEqual((await self.a.get(base + "/image?path=头模/head.glb")).status_code, 415)
                    delete = {"action": "delete", "path": "头模"}
                    self.assertEqual((await self.a.post(operations, json=delete)).status_code, 409)
                    (await self.a.post(operations, json={**delete, "recursive": True})).raise_for_status()
                    self.assertEqual((await self.a.get(base + "/files?details=true")).json(), [])

    async def test_original_copy_memory_and_stale_tab(self) -> None:
        session = await self.session()
        for base in (session, self.base):
            original = await self.a.post(base + "/uploads", params={"name": NAME, "size": len(MODEL)}, content=MODEL)
            upload_id = original.raise_for_status().json()["id"]
            url = base + "/uploads/" + upload_id
            await self.verify_transfer(url, MODEL)
            copy = {"action": "copy", "path": "user_upload/" + NAME, "destination": "副本.glb"}
            operations = base + "/file-operations"
            self.assertEqual((await self.a.post(operations, json=copy)).status_code, 403)
            self.assertEqual((await self.a.post(operations, json={**copy, "upload_id": str(uuid4())})).status_code, 404)
            (await self.a.post(operations, json={**copy, "upload_id": upload_id})).raise_for_status()
            (await self.a.delete(url)).raise_for_status()
            self.assertEqual((await self.a.get(base + "/download?path=副本.glb")).content, MODEL)
            for path in ("user_upload/保留", "memory/记忆"):
                response = await self.a.post(operations, json={"action": "delete", "path": path})
                self.assertEqual(response.status_code, 403)
                self.assertEqual((await self.a.post(base + "/files?size=0&path=" + path)).status_code, 403)
        await self.files.write_file("memory/记忆.md", "动画", None)
        self.assertEqual((await self.a.get(self.base + "/download?path=memory/记忆.md")).content, "动画".encode())
        self.assertEqual((await self.a.get(session + "/download?path=memory/记忆.md")).status_code, 403)
        await self.a.put("/auth/execution-environment", json={"environment": "windows"})
        changed = session + "/file-operations?execution_environment=sandbox"
        response = await self.a.post(changed, json={"action": "delete", "path": "副本.glb"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual((await self.a.get(session + "/download?path=副本.glb&execution_environment=sandbox")).status_code, 409)

    async def test_large_file_and_closing_download_early(self) -> None:
        session = await self.session("windows")
        size = MAX_UPLOAD + len(MODEL)

        async def blocks() -> AsyncIterator[bytes]:
            chunk = bytes(1024 * 1024)
            for _ in range(32):
                yield chunk
            yield MODEL

        query = {"path": NAME, "size": size}
        cloud = await self.a.post(self.base + "/files", params=query, content=blocks())
        self.assertEqual(cloud.status_code, 413)
        (await self.a.post(session + "/files", params=query, content=blocks())).raise_for_status()
        path = session + "/download"
        params = {"path": NAME, "preview": True}
        self.assertEqual((await self.a.get(path, params=params)).status_code, 413)
        result = await self.a.get(path, params=params, headers={"Range": f"bytes=-{len(MODEL)}"})
        self.assertEqual((result.status_code, result.content), (206, MODEL))
        files = await app.state.sessions.workspace_for_session(self.owner, UUID(session.split("/")[-1]))
        response = await files.download(NAME)
        self.assertEqual(len(await anext(response.aiter_bytes())), 65536)
        await response.aclose()
        (await self.a.post(session + "/file-operations", json={"action": "delete", "path": NAME})).raise_for_status()

    async def test_agent_checks_binary_and_manages_file_in_both_scopes(self) -> None:
        session = await self.session()
        for base, binding in ((session, {"session_id": session.split("/")[-1]}), (self.base, {"workspace_id": self.id})):
            await self.put_file(base, NAME, MODEL)
            with patch.object(app.state, "agent", Agent(FunctionModel(manage))):
                chat = (await self.a.post("/chat", json={"message": "检查并改名", **binding})).raise_for_status()
                self.assertEqual(chat.json()["reply"], "已检查.glb")
            self.assertEqual((await self.a.get(base + "/download?path=已检查.glb")).content, MODEL)

    @skipUnless(os.environ.get("MOEGAL_TEST_LIVE_SANDBOX") == "1", "需要已部署的 Sandbox 和 Filesystem")
    async def test_live_memory_after_command_in_one_reply(self) -> None:
        """重放先建目录，再同批写入两份记忆、读回并核对容器回收后的文件。"""
        memory = {
            "memory/visual-hull-paper.md": "# 视壳\n" + "已核对资料。\n" * 1200,
            "memory/MEMORY.md": "[视壳](visual-hull-paper.md)",
        }

        def remember(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            parts = messages[-1].parts
            last = parts[-1]
            if isinstance(last, UserPromptPart):
                return ModelResponse(parts=[ToolCallPart("list_directory", {"path": ""})])
            if last.tool_name == "list_directory":
                return ModelResponse(parts=[ToolCallPart("run_command", {"command": "mkdir -p memory"})])
            if last.tool_name == "run_command":
                self.assertEqual(last.model_response_object()["exit_code"], 0)
                return ModelResponse(parts=[
                    ToolCallPart("write_file", {"path": path, "content": content, "expected_version": None})
                    for path, content in memory.items()
                ])
            results = [part.model_response_object() for part in parts]
            self.assertEqual({item["path"] for item in results}, set(memory))
            if last.tool_name == "write_file":
                return ModelResponse(parts=[ToolCallPart("read_file", {"path": path}) for path in memory])
            self.assertEqual({item["path"]: item["content"] for item in results}, memory)
            return ModelResponse(parts=[TextPart("已保存")])

        with patch.object(app.state, "agent", Agent(FunctionModel(remember))):
            response = await self.a.post("/chat", json={"message": "请写入记忆", "workspace_id": self.id})
            self.assertEqual(response.raise_for_status().json()["reply"], "已保存")
        for path, content in memory.items():
            saved = await self.a.get(self.base + "/file", params={"path": path})
            self.assertEqual(saved.raise_for_status().json()["content"], content)
