"""真实 PostgreSQL、文件网关与离线模型的附件回归用例。"""
import asyncio
import json
import errno
from contextlib import AsyncExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from uuid import uuid4

import httpx
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart, ToolReturnPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from filesystem_service.uploads import MAX_UPLOAD
from moegal_factory.app import app
from tests.services import test_services


class GatewayUploadTests(IsolatedAsyncioTestCase):
    async def test_stream_limit_and_failed_reservation_preserve_original(self):
        from filesystem_service.app import create_app
        root = Path(self.enterContext(TemporaryDirectory()))
        service = create_app(root, "test")
        await self.enterAsyncContext(service.router.lifespan_context(service))
        api = await self.enterAsyncContext(httpx.AsyncClient(base_url="http://files", transport=httpx.ASGITransport(app=service),
                                                             headers={"Authorization": "Bearer test"}))
        owner, session, item = (str(uuid4()) for _ in range(3))
        chunk = bytes(65536)
        async def chunks():
            for _ in range(MAX_UPLOAD // len(chunk)):
                yield chunk
        raw = "/staging/" + owner + "/" + item
        base = f"/uploads/session/{owner}/{session}/{item}"
        staged = await api.put(raw, params={"size": MAX_UPLOAD}, content=chunks())
        self.assertEqual(staged.raise_for_status().json()["size"], MAX_UPLOAD)
        with patch("filesystem_service.uploads.shutil.copyfileobj", side_effect=OSError(errno.ENOSPC, "full")):
            self.assertEqual((await api.put(base + "/reservation")).status_code, 413)
        self.assertFalse(list(root.rglob("*.part")))
        self.assertTrue((root / ".uploads" / "draft" / owner / item).is_file())
        (await api.put(base + "/reservation")).raise_for_status()
        # 事务中断后的重新预留须安全回收前一份副本。
        (await api.put(base + "/reservation")).raise_for_status()
        (await api.put(base, params={"name": "boundary.bin"})).raise_for_status()
        target = root / ".uploads" / "session" / owner / session / "user_upload" / "boundary.bin"
        self.assertEqual(target.stat().st_size, MAX_UPLOAD)


class UploadTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        await self.enterAsyncContext(test_services(self.root))
        self.enterContext(patch("moegal_factory.app.create_provider"))
        self.enterContext(patch("moegal_factory.app.create_agent", return_value=Agent(FunctionModel(
            lambda m, i: ModelResponse(parts=[TextPart("收到")]), stream_function=self.stream))))
        self.enterContext(patch("moegal_factory.app.create_title_agent", return_value=Agent(FunctionModel(
            lambda m, i: ModelResponse(parts=[TextPart("附件")])))))
        self.server = await self.enterAsyncContext(AsyncExitStack())
        await self.server.enter_async_context(app.router.lifespan_context(app))
        self.user, self.other = [await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test")) for _ in range(2)]
        for name, client in (("owner", self.user), ("other", self.other)):
            result = await client.post("/auth/register", json={"username": name, "password": "secret-pass"})
            result.raise_for_status()
        self.gate = asyncio.Event()

    async def stream(self, messages, info):
        last = messages[-1].parts[-1]
        if isinstance(last, ToolReturnPart):
            yield last.model_response_object()["text"]
        elif last.content.startswith("本轮附件"):
            ref = json.loads(last.content.split("：", 1)[1])[0]
            if ref["deleted"]:
                yield "文件已删除"
            else:
                self.assertIn("read_upload", {tool.name for tool in info.function_tools})
                yield {0: DeltaToolCall(name="read_upload", json_args=json.dumps({"id": ref["id"]}), tool_call_id="read1")}
        else:
            if last.content == "等待":
                await self.gate.wait()
            yield "收到"

    async def stage(self, name="资料.txt", raw=b"content", base="/uploads/drafts"):
        resp = await self.user.post(base, params={"size": len(raw), "name": name}, content=raw)
        return resp.raise_for_status().json()

    async def test_image_preview_scope_and_corrupt_draft(self):
        from tests.test_images import png

        ref = await self.stage("picture.png", png())
        path = f"/uploads/drafts/{ref['id']}/preview"
        self.assertEqual((await self.other.get(path)).status_code, 404)
        self.assertEqual((await self.user.get(path)).status_code, 200)
        broken = await self.stage("broken.png", png()[:20])
        self.assertIn("image_error", broken)
        rejected = await self.user.put(f"/sessions/{uuid4()}/turns/{uuid4()}", json={
            "create_session": True, "attachment_ids": [broken["id"]],
        })
        self.assertEqual(rejected.status_code, 422)
        self.assertEqual((await self.user.get(f"/uploads/drafts/{broken['id']}/preview")).status_code, 415)
        self.assertEqual((await self.user.delete(f"/uploads/drafts/{broken['id']}")).status_code, 204)

    async def test_first_turn_replay_read_delete_and_isolation(self):
        text = "动画师"
        ref = await self.stage(raw=text.encode())
        session, tid = str(uuid4()), str(uuid4())
        base = "/sessions/" + session
        url = base + "/turns/" + tid
        body = {"create_session": True, "attachment_ids": [ref["id"]]}
        for _ in range(2):
            (await self.user.put(url, json=body)).raise_for_status()
        (await self.user.get(base + "/events")).raise_for_status()
        turn, = (await self.user.get(base)).json()["turns"]
        self.assertEqual((turn["user"], turn["assistant"], turn["attachments"]), ("", text, [ref]))
        original = base + "/uploads/" + ref["id"]
        self.assertEqual((await self.user.get(original)).content, text.encode())
        self.assertEqual((await self.other.get(original)).status_code, 404)
        foreign = await self.other.put("/sessions/" + str(uuid4()) + "/turns/" + tid, json=body)
        self.assertIn(foreign.status_code, (404, 422))
        second = await self.stage()
        self.assertEqual((await self.user.put(url, json={**body, "attachment_ids": [second["id"]]})).status_code, 409)
        (await self.user.delete(original)).raise_for_status()
        new = await self.stage(base=base + "/uploads")
        self.assertNotEqual(new["id"], ref["id"])
        self.assertEqual((await self.user.get(original)).status_code, 404)
        self.assertTrue((await self.user.get(base)).json()["turns"][0]["attachments"][0]["deleted"])
        (await self.user.delete(base)).raise_for_status()
        self.assertFalse(list((self.root / ".uploads" / "session").glob("*/" + session)))

    async def test_project_sharing_download_and_cleanup(self):
        project = (await self.user.post("/workspaces", json={"name": "共享资料"})).json()["id"]
        base = "/workspaces/" + project + "/uploads"
        binary = bytes(range(256))
        ref, duplicate = await asyncio.gather(self.stage("设定.bin", binary, base), self.stage("设定.bin", binary, base))
        self.assertEqual({ref["name"], duplicate["name"]}, {"设定.bin", "设定 (2).bin"})
        (await self.user.get(base + "/" + ref["id"])).raise_for_status()
        ref = await self.stage()
        result = await self.user.post("/chat", json={"workspace_id": project, "attachment_ids": [ref["id"]]})
        session = result.raise_for_status().json()["session_id"]
        self.assertEqual(result.json()["reply"], "content")
        items = (await self.user.get("/sessions/" + session + "/uploads")).json()
        self.assertEqual(len(items), 3)
        (await self.user.delete("/sessions/" + session)).raise_for_status()
        self.assertEqual((await self.user.get(base + "/" + duplicate["id"])).content, binary)
        (await self.user.delete("/workspaces/" + project)).raise_for_status()
        await app.state.sessions.uploads.recover()
        self.assertFalse(list((self.root / ".uploads" / "project").glob("*/" + project)))

    async def test_quota_rollback_expiry_and_read_only_project(self):
        workspace = (await self.user.post("/workspaces", json={"name": "配额"})).json()["id"]
        base = "/workspaces/" + workspace
        text = b"x" * 16383 + "小夏".encode()
        ref = await self.stage("人物.txt", text, base + "/uploads")
        from moegal_factory.workspaces.uploads import UploadScope
        from filesystem_service.contracts import WorkspaceError
        owner = (await self.user.get("/auth/me")).json()["id"]
        scope = UploadScope(owner, "project", workspace)
        uploads = app.state.sessions.uploads
        _, part = await uploads.resource(scope, ref["id"], "text")
        _, rest = await uploads.resource(scope, ref["id"], "text", offset=part.json()["next_offset"])
        self.assertEqual((part.json()["text"] + rest.json()["text"]).encode(), text)
        self.assertIsNone(rest.json()["next_offset"])
        files = await app.state.workspaces.open(owner, workspace)
        self.assertEqual((await files.read_file("user_upload/人物.txt")).content.encode(), text)
        with self.assertRaises(WorkspaceError) as denied:
            await files.write_file("user_upload/replaced", "修改", None)
        self.assertEqual(denied.exception.status, 403)
        draft = await self.stage("其他.txt", b"12")
        with patch("moegal_factory.workspaces.uploads.SCOPE_LIMIT", len(text) + 1):
            reply = await self.user.put("/sessions/" + str(uuid4()) + "/turns/" + str(uuid4()),
                                        json={"create_session": True, "workspace_id": workspace, "attachment_ids": [draft["id"]]})
        self.assertEqual(reply.status_code, 413)
        self.assertEqual([f.id for f in await uploads.list(scope)], [ref["id"]])
        await uploads.pool.execute("UPDATE moegal_uploads SET created=now()-interval '25 hours' WHERE id=$1", draft["id"])
        await uploads.recover()
        self.assertFalse((self.root / ".uploads" / "draft" / owner / draft["id"]).exists())

    async def test_retry_uses_same_original_and_refuses_changed_bytes(self):
        project = (await self.user.post("/workspaces", json={"name": "重试"})).json()["id"]
        base = "/workspaces/" + project + "/uploads"
        options = {"params": {"name": "a.bin", "size": 3}, "headers": {"Idempotency-Key": str(uuid4())}}
        first = (await self.user.post(base, content=b"abc", **options)).raise_for_status().json()
        second = (await self.user.post(base, content=b"abc", **options)).raise_for_status().json()
        self.assertEqual(first, second)
        self.assertEqual((await self.user.post(base, content=b"abd", **options)).status_code, 409)
        self.assertEqual((await self.user.get(base)).json(), [first])
        from filesystem_service.contracts import WorkspaceError
        uploads = app.state.sessions.uploads
        request = uploads.request
        async def interrupted_publish(method, path, **kwargs):
            if method == "PUT" and path.startswith("/uploads/") and not path.endswith("/reservation"):
                raise WorkspaceError(503, "网关中断")
            return await request(method, path, **kwargs)
        options["headers"] = {"Idempotency-Key": str(uuid4())}
        with patch.object(uploads, "request", side_effect=interrupted_publish):
            self.assertEqual((await self.user.post(base, content=b"two", **options)).status_code, 503)
        retried = (await self.user.post(base, content=b"two", **options)).raise_for_status().json()
        self.assertEqual((await self.user.get(base + "/" + retried["id"])).content, b"two")
        self.assertEqual(len((await self.user.get(base)).json()), 2)

    async def test_recovery_finishes_publication_and_legacy_migration(self):
        from filesystem_service.app import create_app
        from moegal_factory.workspaces.uploads import UploadScope
        project = (await self.user.post("/workspaces", json={"name": "旧项目"})).json()["id"]
        owner = (await self.user.get("/auth/me")).json()["id"]
        scope = UploadScope(owner, "project", project)
        folder = self.root / owner / project
        (folder / "user_upload").mkdir()
        (folder / "user_upload" / "existing").write_bytes(b"keep")
        fs = create_app(self.root, "migration")
        async with fs.router.lifespan_context(fs):
            self.assertEqual((folder / "user_upload.legacy" / "existing").read_bytes(), b"keep")
        ref = await self.stage(raw=b"restart")
        uploads = app.state.sessions.uploads
        async with uploads.admission(scope, [ref["id"]]):
            pass
        pending = self.root / ".uploads" / "project" / owner / project / (ref["id"] + ".part")
        pending.unlink()
        await self.server.aclose()
        await self.server.enter_async_context(app.router.lifespan_context(app))
        await app.state.sessions.uploads.recover()
        self.assertEqual((await self.user.get("/workspaces/" + project + "/uploads/" + ref["id"])).content, b"restart")

    async def test_queued_deletion_and_invalid_upload(self):
        query = {"name": "x", "size": MAX_UPLOAD + 1}
        self.assertEqual((await self.user.post("/uploads/drafts", params=query)).status_code, 413)
        self.assertEqual((await self.user.post("/uploads/drafts", params={"name": "../outside", "size": 0})).status_code, 422)
        self.assertEqual((await self.user.post("/uploads/drafts", params={"name": "x", "size": 2}, content=b"x")).status_code, 422)
        base = "/sessions/" + str(uuid4())
        (await self.user.put(base + "/turns/" + str(uuid4()), json={"create_session": True, "message": "等待"})).raise_for_status()
        try:
            ref = await self.stage()
            event = await self.user.put(base + "/turns/" + str(uuid4()), json={"attachment_ids": [ref["id"]]})
            self.assertEqual(event.raise_for_status().json()["queued_messages"][0]["attachments"], [ref])
            (await self.user.delete(base + "/uploads/" + ref["id"])).raise_for_status()
        finally:
            self.gate.set()
        (await self.user.get(base + "/events")).raise_for_status()
        self.assertEqual((await self.user.get(base)).json()["turns"][-1]["assistant"], "文件已删除")
