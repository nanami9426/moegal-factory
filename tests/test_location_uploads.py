"""真实上传链路上的本机、云端目录分离及跨环境恢复。"""

from collections.abc import AsyncIterator
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from filesystem_service.contracts import WorkspaceError
from filesystem_service.uploads import MAX_UPLOAD, SCOPE_LIMIT
from moegal_factory.app import app
from moegal_factory.environment import ExecutionEnvironment
from moegal_factory.workspaces.uploads import UploadScope
from tests.services import test_services
from tests.test_images import png


async def stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
    yield "收到"


class LocationUploadTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.cloud = Path(self.enterContext(TemporaryDirectory()))
        self.local = Path(self.enterContext(TemporaryDirectory()))
        settings = await self.enterAsyncContext(test_services(self.cloud))
        settings.native.workspace_root = self.local
        # 仅使用文件适配器。无 PowerShell 的测试机也应能验证存储分发。
        self.enterContext(patch("moegal_factory.app.get_shell_path", return_value="pwsh.exe"))
        # 由测试手动控制发布、冲突和恢复的顺序。
        self.enterContext(patch("moegal_factory.app.reconcile", return_value=None))
        self.enterContext(patch("moegal_factory.app.create_provider"))
        agent = Agent(FunctionModel(
            lambda *_: ModelResponse(parts=[TextPart("收到")]), stream_function=stream,
        ))
        self.enterContext(patch("moegal_factory.app.create_agent", return_value=agent))
        self.enterContext(patch("moegal_factory.app.create_title_agent", return_value=agent))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.uploads = app.state.sessions.uploads
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test"),
        )
        self.owner = (await self.client.post(
            "/auth/register", json={"username": "uploader", "password": "test-password"},
        )).raise_for_status().json()["id"]

    async def choose(self, location: ExecutionEnvironment) -> None:
        (await self.client.put("/auth/execution-environment", json={"environment": location})).raise_for_status()

    async def project(self, location: ExecutionEnvironment) -> str:
        created = await self.client.post("/workspaces", json={"name": "测试", "execution_environment": location})
        return created.raise_for_status().json()["id"]

    async def send_file(
        self,
        name: str,
        data: bytes,
        path: str = "/uploads/drafts",
        *,
        workspace_id: str | None = None,
    ) -> dict:
        params = {"name": name, "size": str(len(data))}
        if workspace_id:
            params["workspace_id"] = workspace_id
        return (await self.client.post(path, params=params, content=data)).raise_for_status().json()

    async def test_large_local_model_stream_replay_and_publish_with_cloud_default(self) -> None:
        project = await self.project("windows")
        block = bytes(1024 * 1024)

        async def model(header: bytes = b"glTF") -> AsyncIterator[bytes]:
            yield header
            for _ in range(33):
                yield block

        size = 33 * len(block) + 4
        params = {"name": "高模.glb", "size": size, "workspace_id": project}
        headers = {"Idempotency-Key": str(uuid4())}
        first = await self.client.post("/uploads/drafts", params=params, headers=headers, content=model())
        ref = first.raise_for_status().json()
        self.assertEqual((ref["size"], ref["execution_environment"]), (size, "windows"))
        self.assertNotIn("image_error", ref)
        with patch.object(self.uploads, "request", side_effect=AssertionError("误读超大草稿")):
            preview = await self.client.get(f"/uploads/drafts/{ref['id']}/preview")
            self.assertEqual(preview.status_code, 413)
        repeat = await self.client.post("/uploads/drafts", params=params, headers=headers, content=model())
        self.assertEqual(repeat.raise_for_status().json(), ref)
        changed = await self.client.post("/uploads/drafts", params=params, headers=headers, content=model(b"xxxx"))
        self.assertEqual(changed.status_code, 409)

        # 历史索引即使缺失图片元数据，也不能把大模型当作图片重新读入内存。
        await self.uploads.pool.execute("UPDATE moegal_uploads SET image_info=NULL WHERE id=$1", ref["id"])
        with patch("moegal_factory.workspaces.uploads.read_image_bytes", side_effect=AssertionError("误读大模型")):
            chat = await self.client.post("/chat", json={"workspace_id": project, "attachment_ids": [ref["id"]]})
            chat.raise_for_status()
        model_path = self.local / "projects" / self.owner / project / "user_upload" / ref["name"]
        self.assertEqual(model_path.stat().st_size, size)
        with model_path.open("rb") as file:
            self.assertEqual(file.read(4), b"glTF")
        with patch.object(self.uploads, "resource", side_effect=AssertionError("误读超大原件")):
            preview = await self.client.get(f"/workspaces/{project}/uploads/{ref['id']}/preview")
            self.assertEqual(preview.status_code, 413)

    async def test_draft_and_directory_quotas_apply_only_to_cloud(self) -> None:
        # 只修改测试库临时 schema 的索引容量，避免测试时实际写入多份 256 MiB 文件。
        async def simulate_full(ref: dict) -> None:
            await self.uploads.pool.execute(
                "UPDATE moegal_uploads SET size=$1 WHERE id=$2", SCOPE_LIMIT + 1, ref["id"],
            )

        await self.choose("windows")
        for location in ("windows", "sandbox"):
            with self.subTest(location=location):
                project = await self.project(location)
                base = f"/workspaces/{project}/uploads"
                published = await self.send_file("asset.glb", b"first", base)
                await simulate_full(published)
                query = {"name": "next.glb", "size": 1}
                panel = await self.client.post(base, params=query, content=b"x")
                self.assertEqual(panel.status_code, 201 if location == "windows" else 413)
                if location == "sandbox":
                    self.assertIn("上传目录", panel.json()["detail"])
                    await self.uploads.recover()
                draft = await self.send_file("draft.glb", b"first", workspace_id=project)
                await simulate_full(draft)
                response = await self.client.post(
                    "/uploads/drafts", params={**query, "workspace_id": project}, content=b"x",
                )
                self.assertEqual(response.status_code, 201 if location == "windows" else 413)
                if location == "sandbox":
                    self.assertIn("草稿", response.json()["detail"])
                    too_large = await self.client.post(base, params={**query, "size": MAX_UPLOAD + 1}, content=b"")
                    self.assertEqual(too_large.status_code, 413)
                    self.assertIn("32 MiB", too_large.json()["detail"])

    async def test_windows_length_validation_and_long_running_upload_recovery(self) -> None:
        await self.choose("windows")
        for declared, status in [(-1, 422), (1, 413), (3, 422)]:
            response = await self.client.post(
                "/uploads/drafts", params={"name": "length.bin", "size": declared}, content=b"xy",
            )
            self.assertEqual(response.status_code, status)

        async def long_transfer() -> AsyncIterator[bytes]:
            yield b"x"
            await self.uploads.pool.execute(
                "UPDATE moegal_uploads SET created=now()-interval '25 hours' WHERE state='receiving'",
            )
            await self.uploads.recover()
            yield b"y"

        response = await self.client.post(
            "/uploads/drafts", params={"name": "length.bin", "size": 2}, content=long_transfer(),
        )
        item = response.raise_for_status().json()["id"]
        await self.uploads.recover()
        self.assertEqual((self.local / ".uploads" / "draft" / self.owner / item).read_bytes(), b"xy")
        self.assertEqual(await self.uploads.pool.fetchval("SELECT count(*) FROM moegal_uploads"), 1)

    async def test_project_draft_and_session_panel_follow_project_even_with_cloud_default(self) -> None:
        project = await self.project("windows")
        project_files = self.local / "projects" / self.owner / project / "user_upload"
        binary = bytes(range(256))
        with patch.object(self.uploads.workspaces.client, "send", side_effect=AssertionError("误用云端存储")):
            draft = await self.send_file("模型.glb", binary, workspace_id=project)
            self.assertEqual(draft["execution_environment"], "windows")
            self.assertFalse((project_files / draft["name"]).exists())
            chat = await self.client.post("/chat", json={"workspace_id": project, "attachment_ids": [draft["id"]]})
            session = "/sessions/" + chat.raise_for_status().json()["session_id"]
            self.assertEqual((project_files / draft["name"]).read_bytes(), binary)
            panel = await self.send_file("模型.glb", b"next", session + "/uploads")
            self.assertEqual(panel["name"], "模型 (2).glb")
            self.assertEqual((project_files / panel["name"]).read_bytes(), b"next")
            self.assertEqual((await self.client.get(session + "/uploads")).json(), [draft, panel])
            (await self.client.delete(session)).raise_for_status()
            self.assertEqual((project_files / draft["name"]).read_bytes(), binary)
            (await self.client.delete("/workspaces/" + project)).raise_for_status()
            await self.uploads.recover()
            self.assertFalse(project_files.parent.exists())
        self.assertFalse(list(self.cloud.rglob("*.glb")))

    async def test_session_limits_and_names_are_separate_while_original_ids_still_work(self) -> None:
        chat = await self.client.post("/chat", json={"message": "开始"})
        key = chat.raise_for_status().json()["session_id"]
        base = f"/sessions/{key}/uploads"
        with patch("moegal_factory.workspaces.uploads.SCOPE_LIMIT", 5):
            cloud = await self.send_file("same.txt", b"cloud", base)
            await self.choose("windows")
            local = await self.send_file("same.txt", b"local", base)
        self.assertEqual(cloud["name"], local["name"])
        self.assertEqual((await self.client.get(base)).json(), [local])
        self.assertEqual((await self.client.get(base + "/" + cloud["id"])).content, b"cloud")
        scope = UploadScope(self.owner, "session", key, "windows")
        for operation in ("text", "file"):
            with self.assertRaises(WorkspaceError) as denied:
                await self.uploads.resource(scope, cloud["id"], operation, include_history=operation == "text")
            self.assertEqual(denied.exception.status, 404)
        self.assertEqual((await self.uploads.resource(scope, local["id"], "text"))[1].json()["text"], "local")
        image = await self.send_file("头像.png", png(), base)
        await self.choose("sandbox")
        cloud_scope = UploadScope(self.owner, "session", key)
        self.assertEqual((await self.client.get(base)).json(), [cloud])
        self.assertEqual(len(await self.uploads.list(cloud_scope, include_history=True)), 3)
        original = base + "/" + image["id"]
        (await self.client.get(original + "/preview")).raise_for_status()
        self.assertEqual((await self.uploads.image_bytes(cloud_scope, UUID(image["id"])))[1], png())
        (await self.client.delete(original)).raise_for_status()
        self.assertEqual((await self.client.get(original)).status_code, 404)
        local_folder = self.local / "sessions" / self.owner / key
        (local_folder / "result.glb").write_bytes(b"test")
        (await self.client.delete("/sessions/" + key)).raise_for_status()
        self.assertFalse(local_folder.exists())
        self.assertFalse((self.cloud / ".uploads" / "session" / self.owner / key).exists())

    async def test_draft_location_is_retained_after_switch_and_mismatch_is_rejected(self) -> None:
        project = await self.project("sandbox")
        await self.choose("windows")
        params = {"name": "draft.png", "size": len(png())}
        headers = {"Idempotency-Key": str(uuid4())}
        response = await self.client.post("/uploads/drafts", params=params, headers=headers, content=png())
        local = response.raise_for_status().json()
        self.assertEqual(local["execution_environment"], "windows")
        with patch("moegal_factory.workspaces.uploads.SCOPE_LIMIT", len(png())):
            cloud = await self.send_file("draft.png", png(), workspace_id=project)
        self.assertEqual(cloud["execution_environment"], "sandbox")
        await self.choose("sandbox")
        replay = await self.client.post("/uploads/drafts", params=params, headers=headers, content=png())
        self.assertEqual(replay.status_code, 409)
        draft_path = "/uploads/drafts/" + local["id"]
        (await self.client.get(draft_path + "/preview")).raise_for_status()
        with patch.object(self.uploads.workspaces.client, "send", side_effect=AssertionError("跨环境传输")):
            rejected = await self.client.post("/chat", json={"workspace_id": project, "attachment_ids": [local["id"]]})
            self.assertEqual(rejected.status_code, 422)
            self.assertIn("重新上传", rejected.json()["detail"])
            (await self.client.delete(draft_path)).raise_for_status()
        self.assertEqual((await self.client.get(draft_path + "/preview")).status_code, 404)
        self.assertFalse(list(self.local.rglob(local["id"])))
        self.assertEqual((await self.client.get(f"/workspaces/{project}/uploads")).json(), [])

    async def test_foreign_project_cannot_select_the_storage_location(self) -> None:
        project = await self.project("windows")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as other:
            (await other.post("/auth/register", json={"username": "another", "password": "test-password"})).raise_for_status()
            forged = await other.post(
                "/uploads/drafts", params={"workspace_id": project, "name": "a.txt", "size": 1}, content=b"x",
            )
            self.assertEqual(forged.status_code, 404)
        self.assertFalse(await self.uploads.pool.fetchval("SELECT EXISTS(SELECT 1 FROM moegal_uploads)"))

    async def test_stale_tab_location_cannot_redirect_drafts_or_panel_uploads(self) -> None:
        project = await self.project("windows")
        params = {"name": "model.glb", "size": 4}
        for path, expected in [
            ("/uploads/drafts", "windows"),
            ("/uploads/drafts?workspace_id=" + project, "sandbox"),
            (f"/workspaces/{project}/uploads", "sandbox"),
        ]:
            stale = httpx.URL(path).copy_merge_params({**params, "execution_environment": expected})
            response = await self.client.post(stale, content=b"glTF")
            self.assertEqual(response.status_code, 409)
        self.assertFalse(await self.uploads.pool.fetchval("SELECT EXISTS(SELECT 1 FROM moegal_uploads)"))

    async def test_recovery_after_local_unavailability_never_republishes_to_cloud(self) -> None:
        project = await self.project("windows")
        draft = await self.send_file("a.txt", b"data", workspace_id=project)
        scope = UploadScope(self.owner, "project", project, "windows")
        async with self.uploads.admission(scope, [draft["id"]]):
            pass
        with patch.object(self.uploads.workspaces.client, "send", side_effect=AssertionError("误用云端存储")):
            with patch.object(self.uploads.workspaces, "local_client", None):
                await self.uploads.recover()
                state = await self.uploads.pool.fetchval("SELECT state FROM moegal_uploads WHERE id=$1", draft["id"])
                self.assertEqual(state, "publishing")
            await self.uploads.recover()
        path = self.local / "projects" / self.owner / project / "user_upload" / draft["name"]
        self.assertEqual(path.read_bytes(), b"data")

    async def test_existing_local_file_is_not_overwritten_or_deleted_on_conflict(self) -> None:
        project = await self.project("windows")
        draft = await self.send_file("model.glb", b"draft", workspace_id=project)
        scope = UploadScope(self.owner, "project", project, "windows")
        async with self.uploads.admission(scope, [draft["id"]]):
            pass
        # 模拟预留后、发布前本机工具在该路径创建了新文件。
        path = self.local / "projects" / self.owner / project / "user_upload" / draft["name"]
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"external")
        with self.assertRaises(WorkspaceError) as error:
            await self.uploads.sync(draft["id"])
        self.assertEqual(error.exception.status, 409)
        await self.uploads.delete(self.owner, draft["id"], scope)
        self.assertEqual(path.read_bytes(), b"external")
