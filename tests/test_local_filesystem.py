"""验证本机文件服务和命令共用目录，清理、冲突与重试不会影响其他文件。"""

import errno
import hashlib
import os
from collections.abc import AsyncIterator
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
from PIL import Image

from filesystem_service.contracts import WorkspaceError
from filesystem_service.images import inspect_image
from filesystem_service.local import LocalStorage
from filesystem_service.uploads import MAX_UPLOAD
from moegal_factory.workspaces.client import WorkspaceFiles
from moegal_factory.workspaces.store import Workspaces
from moegal_factory.workspaces.local import local_client
from moegal_factory.workspaces.uploads import Uploads, UploadScope


class LocalFilesystemTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory())) / "本机 [测试]"
        self.api = await self.enterAsyncContext(local_client(self.root))
        self.owner, self.scope, self.item = uuid4(), uuid4(), uuid4()
        self.storage = LocalStorage(self.root)
        self.project = f"/workspaces/{self.owner}/{self.scope}"
        self.files = WorkspaceFiles(self.api, str(self.owner), self.scope, execution_environment="windows")
        self.raw = f"/staging/{self.owner}/{self.item}"
        self.attachments = f"/uploads/project/{self.owner}/{self.scope}"
        self.session = f"/uploads/session/{self.owner}/{self.scope}"
        self.name = {"name": "角色.glb"}

    async def stage(self, data: bytes) -> None:
        response = await self.api.put(self.raw, params={"size": len(data)}, content=data)
        response.raise_for_status()
        self.assertEqual((await self.api.get(self.raw)).content, data)

    async def reserve(self, scope: str) -> None:
        response = await self.api.put(f"{scope}/{self.item}/reservation", params=self.name)
        response.raise_for_status()

    async def publish(self, scope: str) -> None:
        response = await self.api.put(f"{scope}/{self.item}", params=self.name)
        response.raise_for_status()

    async def test_large_upload_streams_without_decoding_or_reloading_the_original(self) -> None:
        digest = hashlib.sha256()
        header = b"\x89PNG\r\n\x1a\n"
        size = MAX_UPLOAD + len(header)

        async def chunks() -> AsyncIterator[bytes]:
            digest.update(header)
            yield header
            chunk = bytes(256 * 1024)
            for _ in range(MAX_UPLOAD // len(chunk)):
                digest.update(chunk)
                yield chunk

        with (
            patch.object(Path, "read_bytes", side_effect=AssertionError("不可整份读取原件")),
            patch("filesystem_service.images.inspect_image", side_effect=AssertionError("不应当解码")),
        ):
            response = await self.api.put(self.raw, params={"size": size}, content=chunks())
        self.assertEqual(
            response.raise_for_status().json(), {"size": size, "digest": digest.hexdigest(), "image": {}},
        )
        self.assertEqual((await self.api.get(self.raw)).status_code, 413)
        self.name = {"name": "large.png"}
        await self.reserve(self.session)
        await self.publish(self.session)
        await self.publish(self.session)
        path = self.storage.uploads("session", self.owner, self.scope) / self.name["name"]
        self.assertEqual(path.stat().st_size, size)
        preview = await self.api.get(self.session + "/file", params={**self.name, "image": True})
        self.assertEqual(preview.status_code, 413)
        received = hashlib.sha256()
        response = await self.api.download("session", self.owner, self.scope, self.name["name"])
        async for chunk in response.aiter_bytes():
            self.assertLessEqual(len(chunk), 64 * 1024)
            received.update(chunk)
        self.assertTrue(response.is_closed)
        self.assertEqual(received.hexdigest(), digest.hexdigest())

    async def test_local_resource_reads_on_demand_and_closes_after_first_chunk(self) -> None:
        path = self.storage.uploads("session", self.owner, self.scope, create=True) / self.name["name"]
        with path.open("wb") as target:
            target.write(b"glTF")
            target.truncate(MAX_UPLOAD + 1)
        pool = MagicMock()
        pool.fetchrow = AsyncMock(return_value={"state": "ready", "execution_environment": "windows", **self.name})
        db = pool.acquire.return_value.__aenter__.return_value
        db.transaction = MagicMock()
        db.fetchval = AsyncMock(return_value=1)
        uploads = Uploads(Workspaces(pool, None, local_client=self.api))
        scope = UploadScope(str(self.owner), "session", str(self.scope), "windows")
        with (
            path.open("rb") as stream,
            patch("moegal_factory.workspaces.local.open_local_upload", return_value=stream),
            patch.object(uploads, "request", side_effect=AssertionError("本机文件不能经过 ASGI 整包缓冲")),
        ):
            name, response = await uploads.resource(scope, self.item, "file")
            self.assertEqual(name, self.name["name"])
            self.assertEqual(stream.tell(), 0)
            chunks = response.aiter_bytes()
            first = await anext(chunks)
            self.assertEqual(first[:4], b"glTF")
            self.assertEqual(len(first), 64 * 1024)
            self.assertEqual(stream.tell(), len(first))
            await response.aclose()
            self.assertTrue(stream.closed)
            await chunks.aclose()

        # 在本机聊天中回看原先上传的云端附件时，仍按上传记录使用云端网关。
        pool.fetchrow.return_value = {"state": "ready", "execution_environment": "sandbox", **self.name}
        with patch.object(uploads, "request", return_value=httpx.Response(200, content=b"cloud")) as gateway:
            _, response = await uploads.resource(scope, self.item, "file", include_history=True)
            self.assertEqual(response.content, b"cloud")
            gateway.assert_awaited_once_with(
                "GET", self.session + "/file", environment="sandbox", params=self.name, stream=True,
            )

    async def test_local_images_over_pixel_budget_are_regular_attachments(self) -> None:
        buffer = BytesIO()
        Image.new("RGB", (20, 10)).save(buffer, format="PNG")
        data = buffer.getvalue()
        with patch("filesystem_service.images.MAX_IMAGE_PIXELS", 100):
            # 云端仍沿用视觉输入校验，本机保留普通原件，不把像素送进模型。
            self.assertIn("image_error", inspect_image(data))
            response = await self.api.put(self.raw, params={"size": len(data)}, content=data)
        self.assertEqual(response.raise_for_status().json()["image"], {})
        self.assertEqual((await self.api.get(self.raw)).content, data)

    async def test_interruption_full_disk_and_invalid_lengths_clean_up_staging(self) -> None:
        async def interrupted() -> AsyncIterator[bytes]:
            yield b"part"
            raise ConnectionResetError("interrupted")

        for size, code in ((-1, 422), (2, 413), (MAX_UPLOAD + 1, 422)):
            response = await self.api.put(self.raw, params={"size": size}, content=b"abc")
            self.assertEqual(response.status_code, code)
        failed = await self.api.put(self.raw, params={"size": MAX_UPLOAD + 1}, content=interrupted())
        self.assertEqual(failed.status_code, 503)
        with patch("filesystem_service.uploads.os.replace", side_effect=OSError(errno.ENOSPC, "disk full")):
            full = await self.api.put(self.raw, params={"size": 3}, content=b"abc")
        self.assertEqual(full.status_code, 413)
        self.assertFalse(any(self.root.rglob("*.part")))
        self.assertFalse(self.storage.draft(self.owner, self.item).exists())
        await self.stage(b"retry")

    async def test_local_project_shares_files_uploads_and_results(self) -> None:
        self.assertFalse(self.root.exists())
        (await self.api.put(self.project)).raise_for_status()
        cwd = self.storage.workspace("project", self.owner, self.scope)
        self.assertEqual(cwd, self.root / "projects" / str(self.owner) / str(self.scope))
        raw = b"glTF\x00\xff"
        await self.stage(raw)
        await self.reserve(self.attachments)
        await self.reserve(self.attachments)
        self.assertFalse(list(cwd.rglob("*.part")))
        await self.publish(self.attachments)
        await self.publish(self.attachments)
        (await self.api.delete(self.raw)).raise_for_status()
        original = cwd / "user_upload" / self.name["name"]
        self.assertEqual(original.read_bytes(), raw)
        self.assertEqual((await self.api.get(self.attachments + "/file", params=self.name)).content, raw)
        script = await self.files.write_file("script.py", "print('测试')", None)
        self.assertEqual((cwd / "script.py").read_text("utf-8"), "print('测试')")
        self.assertEqual((await self.files.read_file("script.py")).version, script.version)
        (cwd / "model.obj").write_text("v 0 1 2", encoding="utf-8")
        self.assertEqual((await self.files.read_file("model.obj")).content, "v 0 1 2")
        self.assertCountEqual(
            [entry.name for entry in await self.files.list_directory()],
            ["script.py", "model.obj", "user_upload"],
        )
        self.assertEqual([entry.name for entry in await self.files.list_directory("user_upload")], ["角色.glb"])
        with self.assertRaises(WorkspaceError) as denied:
            await self.files.write_file("USER_UPLOAD/new.txt", "x", None)
        self.assertEqual(denied.exception.status, 403)
        # 重启时不运行云端挂载点迁移，也不重命名实际存放文件的 user_upload。
        async with local_client(self.root) as restarted:
            self.assertTrue(original.exists())
            for _ in range(2):
                (await restarted.delete(self.project)).raise_for_status()
                (await restarted.delete(self.attachments + "/file", params=self.name)).raise_for_status()
            self.assertEqual((await restarted.put(self.project)).status_code, 410)
        self.assertFalse(cwd.exists())

    async def test_session_cleanup_does_not_remove_command_outputs_or_other_scopes(self) -> None:
        (await self.api.put(self.project)).raise_for_status()
        await self.stage(b"model")
        await self.reserve(self.session)
        await self.publish(self.session)
        cwd = self.storage.workspace("session", self.owner, self.scope)
        self.assertEqual(cwd, self.root / "sessions" / str(self.owner) / str(self.scope))
        self.assertEqual((cwd / "user_upload" / self.name["name"]).read_bytes(), b"model")
        (cwd / "result").write_bytes(b"result")
        (await self.api.delete(self.session)).raise_for_status()
        self.assertFalse((cwd / "user_upload").exists())
        self.assertEqual((cwd / "result").read_bytes(), b"result")
        for _ in range(2):
            (await self.api.delete(f"/sessions/{self.owner}/{self.scope}")).raise_for_status()
            (await self.api.delete(self.session + "/file", params=self.name)).raise_for_status()
        self.assertFalse(cwd.exists())
        self.assertTrue(self.storage.workspace("project", self.owner, self.scope).is_dir())

    async def test_failed_publication_preserves_conflicting_native_file(self) -> None:
        await self.stage(b"uploaded")
        await self.reserve(self.session)
        self.assertFalse(self.storage.workspace("session", self.owner, self.scope).exists())
        existing = self.storage.uploads("session", self.owner, self.scope, create=True) / self.name["name"]
        existing.write_bytes(b"handwritten")
        for suffix in ("/reservation", ""):
            response = await self.api.put(f"{self.session}/{self.item}{suffix}", params=self.name)
            self.assertEqual(response.status_code, 409)
        params = {**self.name, "item": str(self.item)}
        (await self.api.delete(self.session + "/file", params=params)).raise_for_status()
        self.assertEqual((await self.api.get(self.raw)).content, b"uploaded")
        (await self.api.delete(self.raw + "/reservation")).raise_for_status()
        (await self.api.delete(self.raw)).raise_for_status()
        self.assertEqual(existing.read_bytes(), b"handwritten")

    async def test_rejects_links_in_visible_upload_directory(self) -> None:
        await self.stage(b"upload")
        (await self.api.put(self.project)).raise_for_status()
        outside = self.root.parent / "outside"
        outside.mkdir()
        existing = outside / self.name["name"]
        existing.write_bytes(b"outside")
        link = self.storage.workspace("project", self.owner, self.scope) / "user_upload"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(outside), str(link))
        else:
            link.symlink_to(outside, target_is_directory=True)
        for method in ("GET", "DELETE"):
            response = await self.api.request(method, self.attachments + "/file", params=self.name)
            self.assertEqual(response.status_code, 403)
        with self.assertRaises(WorkspaceError) as denied:
            await self.api.download("project", self.owner, self.scope, self.name["name"])
        self.assertEqual(denied.exception.status, 403)
        response = await self.api.put(f"{self.attachments}/{self.item}/reservation", params=self.name)
        self.assertEqual(response.status_code, 403)
        self.assertEqual((await self.api.delete(self.attachments)).status_code, 403)
        self.assertEqual(await self.files.list_directory(), [])
        (await self.api.delete(self.project)).raise_for_status()
        self.assertEqual(existing.read_bytes(), b"outside")
