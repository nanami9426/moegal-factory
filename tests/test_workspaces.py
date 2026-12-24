import asyncio
import json
import os
import subprocess
import unittest
from contextlib import AsyncExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import httpx
from pydantic_ai import Agent
from pydantic_ai.messages import BinaryContent, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from tests.services import test_services
from moegal_factory.app import app
from filesystem_service.files import MAX_TEXT_BYTES, WorkspaceError

BRIEF = "角色/主角.md"
MEMORY_INDEX = "memory/MEMORY.md"
MEMORY_TOPIC = "memory/animation.md"


def reply(messages, info):
    part = messages[-1].parts[-1]
    prompt = next(p.content for m in reversed(messages) for p in m.parts if isinstance(p, UserPromptPart) and isinstance(p.content, str) and not p.content.startswith("<system>"))
    if isinstance(part, UserPromptPart):
        if part.content == "工具":
            return ModelResponse(parts=[TextPart(",".join(t.name for t in info.function_tools) or "普通聊天")])
        if part.content == "记住项目帧率":
            return ModelResponse(parts=[ToolCallPart("write_file", {
                "path": MEMORY_TOPIC, "content": "动画使用 60 FPS。", "expected_version": None,
            })])
        if part.content in {"更新项目帧率", "忘记项目帧率"}:
            return ModelResponse(parts=[ToolCallPart("read_file", {"path": MEMORY_INDEX})])
        if part.content == "观察图片":
            return ModelResponse(parts=[ToolCallPart("read_image", {"path": "render.png"})])
        if part.content in {"新建", "写入后断开"}:
            return ModelResponse(parts=[ToolCallPart("write_file", {"path": BRIEF, "content": "小夏", "expected_version": None})])
        return ModelResponse(parts=[ToolCallPart("read_file", {"path": BRIEF})])
    if prompt == "写入后断开":
        if part.outcome == "retried":
            return ModelResponse(parts=[ToolCallPart("read_file", {"path": BRIEF})])
        if part.tool_name == "write_file":
            raise RuntimeError("simulated disconnect after file commit")
        return ModelResponse(parts=[TextPart("已有文件：" + part.model_response_object()["content"])])
    assert isinstance(part, ToolReturnPart), type(part)
    if part.tool_name == "read_image":
        from io import BytesIO
        from PIL import Image
        visual = next(item for item in part.content if isinstance(item, BinaryContent))
        return ModelResponse(parts=[TextPart(str(Image.open(BytesIO(visual.data)).getpixel((0, 0))))])
    payload = part.model_response_object()
    if prompt == "记住项目帧率":
        if payload["path"] == MEMORY_TOPIC:
            return ModelResponse(parts=[ToolCallPart("write_file", {
                "path": MEMORY_INDEX, "content": "- [动画规范](animation.md)：帧率。", "expected_version": None,
            })])
        return ModelResponse(parts=[TextPart("已记住")])
    if prompt == "更新项目帧率":
        if part.tool_name == "read_file" and payload["path"] == MEMORY_INDEX:
            return ModelResponse(parts=[ToolCallPart("read_file", {"path": MEMORY_TOPIC})])
        if part.tool_name == "read_file":
            return ModelResponse(parts=[ToolCallPart("write_file", {
                "path": MEMORY_TOPIC, "content": payload["content"].replace("60", "30"),
                "expected_version": payload["version"],
            })])
        return ModelResponse(parts=[TextPart("已更新")])
    if prompt == "忘记项目帧率":
        if part.tool_name == "read_file" and payload["path"] == MEMORY_INDEX:
            return ModelResponse(parts=[ToolCallPart("write_file", {
                "path": MEMORY_INDEX, "content": "# 项目记忆\n", "expected_version": payload["version"],
            })])
        if part.tool_name == "write_file":
            return ModelResponse(parts=[ToolCallPart("read_file", {"path": MEMORY_TOPIC})])
        if part.tool_name == "read_file":
            return ModelResponse(parts=[ToolCallPart("delete_memory_file", {
                "path": MEMORY_TOPIC, "expected_version": payload["version"],
            })])
        return ModelResponse(parts=[TextPart("已删除" if payload["deleted"] else "未删除")])
    if part.tool_name == "read_file":
        return ModelResponse(parts=[ToolCallPart("write_file", {
            "path": BRIEF, "content": payload["content"] + "：动画师", "expected_version": payload["version"],
        })])
    return ModelResponse(parts=[TextPart("已保存 " + payload["path"])])


async def stream(messages, info):
    part = reply(messages, info).parts[0]
    if isinstance(part, ToolCallPart):
        yield {0: DeltaToolCall(name=part.tool_name, json_args=json.dumps(part.args), tool_call_id=part.tool_call_id)}
    else:
        yield part.content


class WorkspaceFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.folder / "project-files"
        settings = await self.enterAsyncContext(test_services(self.root))
        self.local = settings.native.workspace_root
        self.enterContext(patch("moegal_factory.app.get_shell_path", return_value="pwsh.exe"))
        self.enterContext(patch("moegal_factory.app.create_provider"))
        self.enterContext(patch("moegal_factory.app.create_agent", side_effect=lambda _: Agent(FunctionModel(reply, stream_function=stream))))
        self.enterContext(patch("moegal_factory.app.create_title_agent", side_effect=lambda _: Agent(FunctionModel(
            lambda messages, info: ModelResponse(parts=[TextPart("角色")])))))
        self.server = await self.enterAsyncContext(AsyncExitStack())
        await self.server.enter_async_context(app.router.lifespan_context(app))
        self.a, self.b = [await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test")) for _ in range(2)]
        self.owner = (await self.a.post("/auth/register", json={"username": "A", "password": "workspace-test"})).json()["id"]
        (await self.b.post("/auth/register", json={"username": "B", "password": "workspace-test"})).raise_for_status()
        self.project = (await self.a.post("/workspaces", json={"name": " 夏日车站 "})).json()
        self.id = self.project["id"]
        self.base = "/workspaces/" + self.id
        self.files = await app.state.workspaces.open(self.owner, UUID(self.id))
        self.directory = self.root / self.owner / self.id


class WorkspacesTests(WorkspaceFixture):
    async def test_session_files_across_restart_owners_and_transports(self) -> None:
        first = (await self.a.post("/chat", json={"message": "新建"})).raise_for_status().json()
        sid = first["session_id"]
        session = "/sessions/" + sid
        directory = self.root / ".sessions" / self.owner / sid
        self.assertIsNone((await self.a.get(session)).json()["workspace_id"])
        self.assertEqual((directory / BRIEF).read_text("utf-8"), "小夏")
        self.assertEqual((await self.a.get(session + "/files")).json(), [{"kind": "directory", "name": "角色"}])
        for suffix in ("/files", "/file?path=a.md"):
            self.assertEqual((await self.b.get(session + suffix)).status_code, 404)
        for path in (MEMORY_INDEX, "user_upload/原件.txt"):
            self.assertEqual((await self.a.get(session + "/file", params={"path": path})).status_code, 403)
        other = (await self.a.post("/chat", json={"message": "工具"})).json()["session_id"]
        self.assertEqual((await self.a.get(f"/sessions/{other}/files")).json(), [])
        self.assertFalse((directory.parent / other).exists())

        await self.server.aclose()
        await self.server.enter_async_context(app.router.lifespan_context(app))
        turn = session + "/turns/" + str(uuid4())
        (await self.a.put(turn, json={"message": "修改"})).raise_for_status()
        (await self.a.get(session + "/events")).raise_for_status()
        preview = await self.a.get(session + "/file", params={"path": BRIEF})
        self.assertEqual(preview.raise_for_status().json()["content"], "小夏：动画师")
        (await self.a.delete(session)).raise_for_status()
        self.assertFalse(directory.exists())
        self.assertTrue(self.directory.exists())

    async def test_only_uncommitted_first_reply_loses_its_session_directory(self) -> None:
        store = app.state.sessions.store
        root = self.root / ".sessions" / self.owner
        with patch.object(store, "save_reply", side_effect=RuntimeError("模拟首次提交中断")):
            with self.assertRaisesRegex(RuntimeError, "模拟首次提交中断"):
                await self.a.post("/chat", json={"message": "新建"})
        self.assertTrue(root.is_dir())
        self.assertEqual(list(root.iterdir()), [])
        saved = (await self.a.post("/chat", json={"message": "新建"})).raise_for_status().json()
        sid = saved["session_id"]
        # 提交后客户端丢失回执，不能回收已经能从历史找回的文件。
        await app.state.workspaces.discard_unbound_session(self.owner, sid)
        self.assertEqual((root / sid / BRIEF).read_text("utf-8"), "小夏")

    async def test_switch_session_location_and_retry_offline_cleanup(self) -> None:
        sid = (await self.a.post("/chat", json={"message": "新建"})).raise_for_status().json()["session_id"]
        session = "/sessions/" + sid
        cloud = self.root / ".sessions" / self.owner / sid
        local = self.local / "sessions" / self.owner / sid
        (await self.a.put("/auth/execution-environment", json={"environment": "windows"})).raise_for_status()
        stale = await self.a.get(session + "/files", params={"execution_environment": "sandbox"})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual((await self.a.get(session + "/files")).json(), [])
        for content in ("新建", "修改"):
            (await self.a.post("/chat", json={"session_id": sid, "message": content})).raise_for_status()
        self.assertEqual((local / BRIEF).read_text("utf-8"), "小夏：动画师")
        (await self.a.put("/auth/execution-environment", json={"environment": "sandbox"})).raise_for_status()
        preview = await self.a.get(session + "/file", params={"path": BRIEF})
        self.assertEqual(preview.raise_for_status().json()["content"], "小夏")

        # 两端都只运行过文件工具，不能依赖附件索引来发现待清理目录。
        workspaces = app.state.workspaces
        with patch.object(workspaces, "client", None):
            (await self.a.delete(session)).raise_for_status()
            self.assertFalse(local.exists())
            self.assertTrue(cloud.exists())
        await workspaces.recover_sessions()
        self.assertFalse(cloud.exists())

    async def test_project_image_tool_snapshot_survives_file_changes(self):
        from tests.test_images import png
        from moegal_factory.harness.images import ImageContext
        from moegal_factory.workspaces.uploads import UploadScope

        red, blue = png("red"), png("blue")
        target = self.directory / "render.png"
        target.write_bytes(red)
        result = (await self.a.post("/chat", json={"message": "观察图片", "workspace_id": self.id})).raise_for_status().json()
        self.assertEqual(result["reply"], "(255, 0, 0)")
        sid = result["session_id"]
        images = ImageContext(app.state.sessions.uploads, UploadScope(self.owner, "project", self.id), sid, True)
        target.write_bytes(blue)
        listed = await images.list_images(0)
        snapshot, = listed["images"]
        self.assertEqual(snapshot["path"], "render.png")
        ref = (await images.attachment(UUID(snapshot["id"])))[1]
        self.assertEqual((await images.resolve(ref))[0], red)
        _, second_ref = await images.snapshot("same.png", red)
        self.assertEqual(ref.identifier, second_ref.identifier)
        # 删除会话清理快照，但项目原文件保留。
        (await self.a.delete("/sessions/" + sid)).raise_for_status()
        self.assertEqual(target.read_bytes(), blue)
        with self.assertRaises(WorkspaceError):
            await images.resolve(ref)

    async def test_model_tools_across_restart_sessions_and_transports(self):
        self.assertEqual((await self.a.get("/workspaces")).json(), [self.project])
        first = await self.a.post("/chat", json={"message": "新建", "workspace_id": self.id})
        first.raise_for_status()
        self.assertEqual(first.json()["reply"], "已保存 " + BRIEF)
        sid = first.json()["session_id"]
        self.assertEqual((await self.a.get("/sessions/" + sid)).json()["workspace_id"], self.id)
        shared = await self.a.get(f"/sessions/{sid}/file", params={"path": BRIEF})
        self.assertEqual(shared.raise_for_status().json()["content"], "小夏")
        self.assertEqual((self.directory / BRIEF).read_text(encoding="utf-8"), "小夏")
        # The streaming session starts after a fresh application lifespan, using the same account and disk.
        await self.server.aclose()
        async with app.router.lifespan_context(app):
            second = "/sessions/" + str(uuid4())
            turn = second + "/turns/" + str(uuid4())
            body = {"create_session": True, "workspace_id": self.id, "message": "修改"}
            submitted = await self.a.put(turn, json=body)
            self.assertEqual(submitted.status_code, 202)
            self.assertEqual(submitted.json()["workspace_id"], self.id)
            await self.a.get(second + "/events")
            self.assertEqual((await self.a.get(second)).json()["turns"][0]["assistant"], "已保存 " + BRIEF)
            self.assertEqual((await self.a.put(turn, json=body)).status_code, 202)
            for client_sid in ("/sessions/" + sid, second):
                self.assertEqual((await self.a.delete(client_sid)).status_code, 204)
            preview = await self.a.get(self.base + "/file", params={"path": BRIEF})
            self.assertEqual(preview.json()["content"], "小夏：动画师")
            self.assertEqual((await self.a.get(self.base + "/files")).json(), [{"name": "角色", "kind": "directory"}])

    async def test_tools_seen_by_the_model_in_both_chat_transports(self):
        sandbox = AsyncMock(spec=httpx.AsyncClient)
        file_names = {
            "list_directory", "read_file", "write_file", "delete_memory_file",
            "file_info", "read_binary", "manage_file",
        }
        session_files = file_names - {"delete_memory_file"}
        command_names = {"run_command", "submit_command", "list_tasks", "search_tasks", "get_task_result", "cancel_task"}
        cases = (
            (None, None, session_files),
            (self.id, None, file_names),
            (None, sandbox, session_files | command_names),
            (self.id, sandbox, file_names | command_names),
        )
        for project, client, expected in cases:
            with self.subTest(project=project, sandbox=client is not None):
                app.state.sessions.sandbox = client
                body = {"message": "工具", "workspace_id": project}
                reply = await self.a.post("/chat", json=body)
                reply.raise_for_status()

                session = "/sessions/" + str(uuid4())
                submitted = await self.a.put(session + "/turns/" + str(uuid4()), json={**body, "create_session": True})
                submitted.raise_for_status()
                (await self.a.get(session + "/events")).raise_for_status()
                detail = (await self.a.get(session)).json()
                for answer in (reply.json()["reply"], detail["turns"][0]["assistant"]):
                    self.assertCountEqual(answer.split(",") if answer != "普通聊天" else [],
                                          expected | {"list_uploads", "read_upload", "list_images", "read_image"})

        sandbox.put.assert_not_called()
        sandbox.delete.assert_not_called()

    async def test_authorization_binding_and_plain_chat(self):
        self.assertEqual((await self.b.get("/workspaces")).json(), [])
        for path in ("/files", "/file?path=brief.md"):
            self.assertEqual((await self.b.get(self.base + path)).status_code, 404)
        body = {"message": "新建", "workspace_id": self.id}
        self.assertEqual((await self.b.post("/chat", json=body)).status_code, 404)
        turn = "/sessions/" + str(uuid4()) + "/turns/" + str(uuid4())
        self.assertEqual((await self.b.put(turn, json={**body, "create_session": True})).status_code, 404)
        self.assertEqual((await self.a.get(self.base + "/files")).json(), [])
        plain = (await self.a.post("/chat", json={"message": "工具"})).json()
        self.assertEqual(set(plain["reply"].split(",")), {
            "file_info", "read_binary", "manage_file",
            "list_directory", "read_file", "write_file", "list_uploads", "read_upload", "list_images", "read_image",
        })
        self.assertEqual((await self.a.post("/chat", json={**body, "session_id": plain["session_id"]})).status_code, 409)
        bound = (await self.a.post("/chat", json={"message": "工具", "workspace_id": self.id})).json()
        self.assertEqual(set(bound["reply"].split(",")), {"read_file", "write_file", "list_directory", "delete_memory_file",
                                                         "file_info", "read_binary", "manage_file",
                                                         "list_uploads", "read_upload", "list_images", "read_image"})
        continued = await self.a.post("/chat", json={"message": "工具", "session_id": bound["session_id"]})
        self.assertEqual(continued.json()["reply"], bound["reply"])
        conflict = await self.a.put("/sessions/" + bound["session_id"] + "/turns/" + str(uuid4()),
                                    json={"message": "修改", "workspace_id": None})
        self.assertEqual(conflict.status_code, 409)

    async def test_agent_manages_shared_project_memory_and_users_only_read(self):
        self.assertFalse((self.directory / "memory").exists())
        first = (await self.a.post("/chat", json={
            "message": "记住项目帧率", "workspace_id": self.id,
        })).raise_for_status().json()
        self.assertEqual(first["reply"], "已记住")
        preview = (await self.a.get(self.base + "/file", params={"path": MEMORY_TOPIC})).raise_for_status().json()
        self.assertEqual(preview["content"], "动画使用 60 FPS。")
        self.assertEqual((await self.a.get(self.base + "/files", params={"path": "memory"})).json(), [
            {"name": "animation.md", "kind": "file"}, {"name": "MEMORY.md", "kind": "file"},
        ])
        for method in ("PUT", "DELETE"):
            response = await self.a.request(method, self.base + "/file", params={"path": MEMORY_TOPIC}, json={
                "path": MEMORY_TOPIC, "expected_version": preview["version"], "content": "直接修改",
            })
            self.assertEqual(response.status_code, 405)
        self.assertEqual((await self.a.delete(self.base + "/memory-file", params={
            "path": MEMORY_TOPIC, "expected_version": preview["version"],
        })).status_code, 405)
        self.assertEqual((await self.b.get(self.base + "/file", params={"path": MEMORY_TOPIC})).status_code, 404)
        other = (await self.a.post("/workspaces", json={"name": "另一个项目"})).raise_for_status().json()["id"]
        self.assertEqual((await self.a.get(f"/workspaces/{other}/file", params={"path": MEMORY_TOPIC})).status_code, 404)

        # 记忆属于项目，不属于创建它的聊天或 Harness 进程。
        (await self.a.delete("/sessions/" + first["session_id"])).raise_for_status()
        await self.server.aclose()
        async with app.router.lifespan_context(app):
            second = "/sessions/" + str(uuid4())
            turn = second + "/turns/" + str(uuid4())
            (await self.a.put(turn, json={"create_session": True, "workspace_id": self.id,
                                         "message": "更新项目帧率"})).raise_for_status()
            (await self.a.get(second + "/events")).raise_for_status()
            self.assertEqual((await self.a.get(second)).json()["turns"][0]["assistant"], "已更新")
            self.assertEqual((await self.a.get(self.base + "/file", params={"path": MEMORY_TOPIC})).json()["content"],
                             "动画使用 30 FPS。")
            forgotten = (await self.a.post("/chat", json={
                "message": "忘记项目帧率", "workspace_id": self.id,
            })).raise_for_status().json()
            self.assertEqual(forgotten["reply"], "已删除")
            self.assertEqual((await self.a.get(self.base + "/file", params={"path": MEMORY_TOPIC})).status_code, 404)
            self.assertEqual((await self.a.get(self.base + "/file", params={"path": MEMORY_INDEX})).json()["content"],
                             "# 项目记忆\n")
            (await self.a.delete(self.base)).raise_for_status()
            self.assertFalse((self.directory / "memory").exists())

    async def test_memory_delete_requires_current_version_and_document_path(self):
        old = await self.files.write_file(MEMORY_TOPIC, "旧记忆", None)
        current = await self.files.write_file(MEMORY_TOPIC, "新记忆", old.version)
        outside = await self.files.write_file("animation.md", "项目资料", None)
        for path, version, status in (
            (MEMORY_TOPIC, old.version, 409), ("animation.md", outside.version, 403),
            ("memory", current.version, 403), ("memory/../animation.md", outside.version, 422),
            ("memory/missing.md", current.version, 404),
        ):
            with self.subTest(path=path), self.assertRaises(WorkspaceError) as error:
                await self.files.delete_memory_file(path, version)
            self.assertEqual(error.exception.status, status)
        self.assertEqual((await self.files.read_file(MEMORY_TOPIC)).content, "新记忆")
        self.assertEqual((await self.files.read_file(outside.path)).content, "项目资料")
        (self.directory / "memory" / "nested").mkdir()
        (self.directory / "memory" / "binary").write_bytes(b"\x00binary")
        for path, status in (("memory/nested", 422), ("memory/binary", 415)):
            with self.subTest(path=path), self.assertRaises(WorkspaceError) as error:
                await self.files.delete_memory_file(path, current.version)
            self.assertEqual(error.exception.status, status)
        await self.files.delete_memory_file(MEMORY_TOPIC, current.version)
        self.assertFalse((self.directory / MEMORY_TOPIC).exists())

    async def test_remove_permanently_deletes_only_the_owned_project_and_its_contents(self):
        active = (await self.a.post("/workspaces", json={"name": "冬夜"})).json()
        others = [(await self.a.post("/chat", json=body)).json()["session_id"] for body in
                  ({"message": "工具", "workspace_id": active["id"]}, {"message": "工具"})]
        chat = await self.a.post("/chat", json={"message": "新建", "workspace_id": self.id})
        chat.raise_for_status()
        session = "/sessions/" + chat.json()["session_id"]
        self.assertEqual((await self.b.delete(self.base)).status_code, 404)
        self.assertEqual((await self.a.get(self.base + "/files")).status_code, 200)
        self.assertEqual((await self.a.delete(self.base)).status_code, 204)
        self.assertEqual((await self.a.delete(self.base)).status_code, 204)
        await self.server.aclose()
        async with app.router.lifespan_context(app):
            self.assertEqual((await self.a.get("/workspaces")).json(), [active])
            self.assertEqual((await self.a.get(self.base + "/files")).status_code, 404)
            self.assertEqual((await self.a.post("/chat", json={"message": "工具", "workspace_id": self.id})).status_code, 404)
            self.assertEqual((await self.a.get(session)).json()["detail"]["code"], "session_deleted")
            self.assertEqual({row["session_id"] for row in (await self.a.get("/sessions")).json()["sessions"]}, set(others))
            self.assertFalse(self.directory.exists())
            self.assertTrue((self.root / self.owner / active["id"]).is_dir())
            self.assertEqual((await self.b.delete(self.base)).status_code, 404)

    async def test_late_first_session_write_cannot_recreate_a_deleted_project_chat(self):
        started, release = asyncio.Event(), asyncio.Event()
        store = app.state.sessions.store
        write = store.write_record

        async def delayed_write(*args, **kwargs):
            started.set()
            await release.wait()
            return await write(*args, **kwargs)

        with patch.object(store, "write_record", delayed_write):
            path = f"/sessions/{uuid4()}/turns/{uuid4()}"
            pending = asyncio.create_task(self.a.put(path, json={
                "create_session": True, "workspace_id": self.id, "message": "工具",
            }))
            try:
                await asyncio.wait_for(started.wait(), 3)
                self.assertEqual((await self.a.delete(self.base)).status_code, 204)
            finally:
                release.set()
                response = await pending
        self.assertEqual(response.status_code, 404)
        self.assertEqual((await self.a.get("/sessions")).json()["sessions"], [])

    async def test_retry_after_workspace_directory_cleanup_fails(self):
        await self.files.write_file(BRIEF, "内容", None)
        with patch("filesystem_service.app.shutil.rmtree", side_effect=PermissionError):
            self.assertEqual((await self.a.delete(self.base)).status_code, 503)
        self.assertEqual((await self.a.get(self.base + "/files")).status_code, 404)
        self.assertTrue(self.directory.is_dir())
        await self.server.aclose()
        async with app.router.lifespan_context(app):
            self.assertEqual((await self.a.delete(self.base)).status_code, 204)
            self.assertFalse(self.directory.exists())
            self.assertEqual((await self.a.get("/workspaces")).json(), [])
            from moegal_factory.workspaces.client import WorkspaceFiles
            stale = WorkspaceFiles(app.state.workspaces.client, self.owner, UUID(self.id))
            with self.assertRaises(WorkspaceError):
                await stale.write_file("late.md", "迟到", None)

    async def test_retry_after_write_preserves_later_edits(self):
        session = "/sessions/" + str(uuid4())
        turn = session + "/turns/" + str(uuid4())
        body = {"create_session": True, "workspace_id": self.id, "message": "写入后断开"}
        self.assertEqual((await self.a.put(turn, json=body)).status_code, 202)
        await self.a.get(session + "/events")
        self.assertEqual((await self.a.get(session)).json()["turns"][0]["status"], "failed")
        initial = await self.files.read_file(BRIEF)
        await self.files.write_file(BRIEF, "另一个会话修改过", initial.version)
        retried = await self.a.put(turn, json={"message": body["message"], "attempt": 2})
        self.assertEqual(retried.status_code, 202)
        await self.a.get(session + "/events")
        result = (await self.a.get(session)).json()["turns"][0]
        self.assertEqual(result["assistant"], "已有文件：另一个会话修改过")
        self.assertEqual((await self.files.read_file(BRIEF)).content, "另一个会话修改过")

    async def test_create_retries_share_one_project_after_filesystem_recovers(self):
        headers = {"Idempotency-Key": str(uuid4())}
        body = {"name": "重试创建"}
        with patch.object(app.state.workspaces.client, "request",
                          new=AsyncMock(side_effect=httpx.ConnectError("service offline"))):
            response = await self.a.post("/workspaces", headers=headers, json=body)
            self.assertEqual(response.status_code, 503)
            self.assertEqual((await self.a.get("/workspaces")).json(), [self.project])
        created = await self.a.post("/workspaces", headers=headers, json=body)
        self.assertEqual(created.status_code, 201)
        self.assertEqual((await self.a.post("/workspaces", headers=headers, json=body)).json(), created.json())
        self.assertEqual(len((await self.a.get("/workspaces")).json()), 2)
        self.assertEqual((await self.a.delete("/workspaces/" + created.json()["id"])).status_code, 204)
        self.assertEqual((await self.a.post("/workspaces", headers=headers, json=body)).status_code, 410)

    async def test_concurrent_versioned_writes(self):
        saved = await self.files.write_file("说明.md", "旧版本", None)
        async def write(value):
            files = await app.state.workspaces.open(self.owner, UUID(self.id))
            try:
                await files.write_file(saved.path, value, saved.version)
                return 200
            except WorkspaceError as exc:
                return exc.status
        self.assertEqual(sorted(await asyncio.gather(write("新版 A"), write("新版 B"))), [200, 409])
        with self.assertRaises(WorkspaceError):
            await self.files.write_file(saved.path, "覆盖", None)
        self.assertIn((await self.files.read_file(saved.path)).content, ["新版 A", "新版 B"])
        with self.assertRaises(WorkspaceError):
            await self.files.write_file("missing", "重新创建", saved.version)

    async def test_links_paths_binary_and_size_limit(self):
        for path in ("../外部", "/etc/file", "C:/outside", r"..\outside", "safe/file:stream", "aux.txt"):
            with self.subTest(path=path), self.assertRaises(WorkspaceError):
                await self.files.write_file(path, "内容", None)
        outside = self.folder / "outside"
        outside.mkdir()
        (outside / "secret").write_text("private", encoding="utf-8")
        link = self.directory / "link"
        if os.name == "nt":
            # Directory junctions require no symlink privilege on Windows.
            subprocess.run(["powershell", "-NoProfile", "-Command",
                            "New-Item -ItemType Junction -Path $env:TEST_LINK -Target $env:TEST_DIR | Out-Null"],
                           env={**os.environ, "TEST_LINK": str(link), "TEST_DIR": str(outside)}, check=True)
        else:
            link.symlink_to(outside, target_is_directory=True)
        self.assertEqual((await self.a.get(self.base + "/file", params={"path": "link/secret"})).status_code, 403)
        with self.assertRaises(WorkspaceError):
            await self.files.write_file("link/new.txt", "no", None)
        self.assertFalse((outside / "new.txt").exists())
        (self.directory / "model.glb").write_bytes(b"\x00binary")
        self.assertIn("model.glb", [entry.name for entry in await self.files.list_directory()])
        self.assertEqual((await self.a.get(self.base + "/file?path=model.glb")).status_code, 415)
        with self.assertRaises(WorkspaceError):
            await self.files.read_image("link/secret")
        with self.assertRaises(WorkspaceError):
            await self.files.read_image("../outside.png")
        limit = await self.files.write_file("large", "x" * MAX_TEXT_BYTES, None)
        with self.assertRaises(WorkspaceError):
            await self.files.write_file("large", "x" * (MAX_TEXT_BYTES + 1), limit.version)
        self.assertEqual((await self.files.read_file("large")).version, limit.version)
