"""原生文件入口只为已配对、已登录的桌面解析本机引用。"""

import hmac
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx

from moegal_factory.app import create_app
from moegal_factory.native_files import DesktopBridge
from tests.services import local_settings, sign_in


class NativeFiles(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        settings = local_settings(Path(folder.name))
        self.root = settings.native.workspace_root
        app = create_app(settings)
        await self.enterAsyncContext(app.router.lifespan_context(app))
        if sys.platform != "win32":
            app.state.desktop_bridge = DesktopBridge(self.root, 5000, "")
        self.pair = app.state.desktop_bridge
        self.api = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:5000",
        ))
        self.owner = await sign_in(self.api, True)
        self.auth = {"X-Moegal-Desktop": self.pair.key, "X-Moegal-User": self.owner}
        self.project = (await self.api.post("/workspaces", json={"name": "场景"})).raise_for_status().json()["id"]
        self.ref = {"collection": "workspaces", "id": self.project, "kind": "directory"}
        self.folder = self.root / "projects" / self.owner / self.project

    async def resolve(self, **fields: object) -> httpx.Response:
        """以本次配对信息解析项目引用，fields 覆盖目标文件类型、路径和版本。"""
        return await self.api.post("/auth/desktop-file", json={**self.ref, **fields}, headers=self.auth)

    async def test_paired_user_only(self) -> None:
        nonce = uuid4().hex
        info = await self.api.get("/auth/runtime", headers={"X-Moegal-Challenge": nonce})
        self.assertEqual(info.headers["X-Moegal-Bridge"], self.pair.id)
        self.assertEqual(info.headers["X-Moegal-Proof"], hmac.digest(self.pair.key.encode(), nonce.encode(), "sha256").hex())
        self.assertNotIn(self.pair.key, str(info.headers))
        self.assertNotIn("X-Moegal-Bridge", (await self.api.get("/auth/runtime")).headers)
        for headers in ({}, {"X-Moegal-Desktop": "0" * 64}):
            self.assertEqual((await self.api.post("/auth/desktop-file", json=self.ref, headers=headers)).status_code, 403)
        self.assertEqual((await self.resolve()).raise_for_status().json()["path"], f"projects/{self.owner}/{self.project}")
        self.assertEqual((await self.resolve(id=str(uuid4()))).status_code, 404)
        self.auth["X-Moegal-User"] = str(uuid4())
        self.assertEqual((await self.resolve()).status_code, 401)
        self.api.cookies.clear()
        self.assertEqual((await self.resolve()).status_code, 401)

    async def test_versions_reserved_paths_and_links(self) -> None:
        path = "角色/主角 #1.txt"
        file = self.folder / path
        file.parent.mkdir()
        file.write_bytes(b"one")
        metadata = (await self.api.get(f"/workspaces/{self.project}/file-info", params={"path": path})).json()
        ref = {"kind": "file", "path": path, "version": metadata["version"]}
        response = (await self.resolve(**ref)).raise_for_status()
        self.assertEqual(response.json()["path"], f"projects/{self.owner}/{self.project}/{path}")
        self.assertEqual((await self.resolve(path="角色")).status_code, 200)
        file.write_bytes(b"second")
        self.assertEqual((await self.resolve(**ref)).status_code, 409)
        for bad in ("../outside.txt", "C:/tmp/x", "/x", "abc\\x", "NUL.txt", "x:stream", "user_upload/x"):
            self.assertIn((await self.resolve(kind="file", path=bad)).status_code, [403, 422], bad)
        self.assertEqual((await self.resolve(kind="file", path=path, upload_id=str(uuid4()))).status_code, 422)
        os.link(file, file.with_name("alias.txt"))
        self.assertEqual((await self.resolve(kind="file", path=path)).status_code, 403)
        self.assertEqual((await self.resolve(path="missing")).status_code, 404)
        self.assertFalse((self.folder / "missing").exists())

    async def test_upload_by_id_only_and_no_reuse_after_removal(self) -> None:
        uploads = f"/workspaces/{self.project}/uploads"
        draft = (await self.api.post("/uploads/drafts?name=a.png&size=3", content=b"123")).raise_for_status().json()
        self.assertEqual((await self.resolve(kind="upload", upload_id=draft["id"])).status_code, 404)
        item = (await self.api.post(uploads + "?name=scene.txt&size=3", content=b"abc")).raise_for_status().json()
        ref = {"kind": "upload", "upload_id": item["id"]}
        response = (await self.resolve(**ref)).raise_for_status()
        self.assertTrue(response.json()["path"].endswith("/user_upload/scene.txt"))
        self.assertEqual((await self.resolve(path="user_upload")).status_code, 200)
        self.assertEqual((await self.resolve(kind="file", path="user_upload/scene.txt")).status_code, 403)
        self.assertEqual((await self.resolve(**ref, path="other.txt")).status_code, 422)
        (await self.api.delete(uploads + "/" + item["id"])).raise_for_status()
        (await self.api.post(uploads + "?name=scene.txt&size=3", content=b"xyz")).raise_for_status()
        self.assertEqual((await self.resolve(**ref)).status_code, 404)

    async def test_unknown_session_does_not_create_a_directory(self) -> None:
        session = str(uuid4())
        self.assertEqual((await self.resolve(collection="sessions", id=session)).status_code, 404)
        self.assertFalse((self.root / "sessions" / self.owner / session).exists())
        self.assertEqual((await self.resolve(source="cloud")).status_code, 422)
