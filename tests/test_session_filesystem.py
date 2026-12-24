"""使用临时卷核对普通聊天和项目的文件协议、权限与删除边界。"""

import os
import sys
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import MagicMock, patch
from uuid import uuid4

import httpx
from fastapi import FastAPI

from filesystem_service.app import create_app
from filesystem_service.contracts import WorkspaceError, file_role
from filesystem_service.files import upload_folder
from filesystem_service.local import LocalStorage


class SessionFilesystemTests(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.owner, self.key = uuid4(), uuid4()
        self.session = f"/sessions/{self.owner}/{self.key}"
        self.project = f"/workspaces/{self.owner}/{self.key}"
        self.uploads = f"/uploads/session/{self.owner}/{self.key}"
        self.body = {"path": "模型/说明.txt", "content": "会话", "expected_version": None}

    async def connect(self, local: bool) -> tuple[httpx.AsyncClient, FastAPI, Path]:
        root = self.root / ("windows" if local else "cloud")
        app = create_app(root, "test", local=local)
        await self.enterAsyncContext(app.router.lifespan_context(app))
        api = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://test",
            headers={"Authorization": "Bearer test"},
        ))
        folder = root / ("sessions" if local else ".sessions") / str(self.owner) / str(self.key)
        return api, app, folder

    async def test_session_persists_separately_from_identically_named_project(self) -> None:
        for local in (True, False):
            with self.subTest(local=local):
                api, _, folder = await self.connect(local)
                self.assertEqual((await api.get(self.session + "/files")).json(), [])
                missing = await api.get(self.session + "/files", params={"path": "missing"})
                self.assertEqual(missing.status_code, 404)
                self.assertEqual((await api.put(self.session + "/file", json=self.body)).status_code, 404)
                self.assertFalse(folder.exists())
                (await api.put(self.session)).raise_for_status()
                saved = (await api.put(self.session + "/file", json=self.body)).raise_for_status().json()
                self.assertEqual((folder / self.body["path"]).read_text("utf-8"), "会话")
                conflict = await api.put(self.session + "/file", json=self.body)
                self.assertEqual(conflict.status_code, 409)
                (await api.put(self.project)).raise_for_status()
                other = {**self.body, "content": "项目"}
                (await api.put(self.project + "/file", json=other)).raise_for_status()

                # 模拟在真实工作目录中运行命令，再换一个网关实例来读。
                (folder / "view.png").write_bytes(b"image bytes")
                api, _, _ = await self.connect(local)
                (await api.put(self.session)).raise_for_status()
                image = await api.get(self.session + "/image", params={"path": "view.png"})
                self.assertEqual(image.raise_for_status().content, b"image bytes")
                params = {"path": saved["path"]}
                result = await api.get(self.session + "/file", params=params)
                self.assertEqual(result.json(), {**saved, "content": "会话"})
                for base in (f"/sessions/{uuid4()}/{self.key}", f"/sessions/{self.owner}/{uuid4()}"):
                    self.assertEqual((await api.get(base + "/file", params=params)).status_code, 404)
                for _ in range(2):
                    self.assertEqual((await api.delete(self.session)).status_code, 204)
                self.assertFalse(folder.exists())
                self.assertEqual((await api.get(self.session + "/files")).status_code, 410)
                self.assertEqual((await api.put(self.session)).status_code, 410)
                self.assertEqual((await api.put(self.session + "/file", json=self.body)).status_code, 410)
                self.assertEqual((await api.get(self.project + "/file", params=params)).json()["content"], "项目")
                if local:
                    with self.assertRaisesRegex(WorkspaceError, "聊天已删除"):
                        LocalStorage(self.root / "windows").workspace("session", self.owner, self.key, create=True)

    async def test_memory_and_uploads_do_not_become_session_file_tools(self) -> None:
        self.assertEqual(file_role("Memory/topic.md"), "memory")
        self.assertEqual(file_role("USER_UPLOAD/a"), "upload")
        self.assertEqual(file_role("角色/memory/a"), "regular")
        for local in (True, False):
            with self.subTest(local=local):
                api, _, folder = await self.connect(local)
                (await api.put(self.session)).raise_for_status()
                # 即使命令直接写出了保留名称，也不通过普通文件工具展示或操作。
                for name in ("memory", "user_upload"):
                    (folder / name).mkdir()
                    (folder / name / "a").write_bytes(b"original")
                    for spelling in (name, name.upper()):
                        path = spelling + "/a"
                        listing = await api.get(self.session + "/files", params={"path": spelling})
                        self.assertEqual(listing.status_code, 403)
                        for suffix in ("/file", "/image"):
                            res = await api.get(self.session + suffix, params={"path": path})
                            self.assertEqual(res.status_code, 403)
                        res = await api.put(self.session + "/file", json={**self.body, "path": path})
                        self.assertEqual(res.status_code, 403)
                    self.assertEqual((folder / name / "a").read_bytes(), b"original")
                self.assertEqual((await api.get(self.session + "/files")).json(), [])
                self.assertEqual((await api.delete(self.session + "/memory-file")).status_code, 404)
                (await api.put(self.session + "/file", json={**self.body, "path": "角色/memory/a"})).raise_for_status()
                (await api.put(self.project)).raise_for_status()
                topic = {**self.body, "path": "memory/topic.md"}
                memory = (await api.put(self.project + "/file", json=topic)).raise_for_status().json()
                params = {"path": topic["path"], "expected_version": memory["version"]}
                (await api.delete(self.project + "/memory-file", params=params)).raise_for_status()

    async def test_removing_session_cleans_originals_and_blocks_late_publishes(self) -> None:
        for local in (True, False):
            with self.subTest(local=local):
                api, app, folder = await self.connect(local)
                item = uuid4()
                stage = f"/staging/{self.owner}/{item}"
                publish = self.uploads + f"/{item}"
                params = {"name": "原件.txt"}
                (await api.put(stage, params={"size": 3}, content=b"abc")).raise_for_status()
                (await api.put(publish + "/reservation")).raise_for_status()
                (await api.put(publish, params=params)).raise_for_status()
                read = await api.get(self.uploads + "/file", params=params)
                self.assertEqual(read.content, b"abc")
                # 兼容升级前只有原件没有持久工作目录的云端普通聊天。
                target = (folder / "user_upload" if local
                          else upload_folder(app.state.root, "session", self.owner, self.key))
                self.assertTrue(target.exists())
                (await api.delete(self.session)).raise_for_status()
                self.assertFalse(target.parent.exists())
                self.assertEqual((await api.put(publish + "/reservation")).status_code, 410)
                self.assertEqual((await api.put(publish, params=params)).status_code, 410)
                self.assertFalse(target.parent.exists())

    async def test_session_volume_check_and_quota_endpoint(self) -> None:
        api, app, folder = await self.connect(False)
        health = (await api.get("/health")).raise_for_status().json()
        self.assertIn("session_workspaces", health["capabilities"])
        app.state.quota_url = "http://node"
        app.state.quota_token = "quota-token"
        with patch("filesystem_service.locking.os.path.ismount", return_value=False) as mounted:
            self.assertEqual((await api.put(self.session)).status_code, 503)
            mounted.assert_called_once_with(app.state.root)
            self.assertFalse(folder.exists())
        with (
            patch("filesystem_service.files.gateway_lock", return_value=nullcontext()),
            patch("filesystem_service.app.urllib.request.urlopen") as put,
        ):
            (await api.put(self.session)).raise_for_status()
            request = put.call_args.args[0]
            self.assertEqual(request.full_url, f"http://node/session-quota/{self.owner}/{self.key}")
            self.assertEqual(request.get_header("Authorization"), "Bearer quota-token")
            self.assertEqual(request.method, "PUT")
            self.assertTrue(folder.is_dir())

    async def test_session_lease_and_upload_reservation_rollback(self) -> None:
        api, app, folder = await self.connect(False)
        (await api.put(self.session)).raise_for_status()
        item = uuid4()
        stage = f"/staging/{self.owner}/{item}"
        (await api.put(stage, params={"size": 3}, content=b"abc")).raise_for_status()
        (await api.put(f"{self.uploads}/{item}/reservation")).raise_for_status()
        (await api.delete(stage + "/reservation")).raise_for_status()
        originals = upload_folder(app.state.root, "session", self.owner, self.key)
        self.assertTrue(originals.is_dir())

        app.state.quota_url = "http://node"
        leases = app.state.root / ".sessions" / ".leases"
        leases.mkdir()
        # Windows 单测只模拟 Linux flock 成功，实际检查的标记名、目录和挂载点不变。
        file_lock = patch.dict(sys.modules, {"fcntl": MagicMock()}) if os.name == "nt" else nullcontext()
        with file_lock, patch("filesystem_service.locking.os.path.ismount", return_value=True):
            for suffix in (".busy", ".job." + str(uuid4())):
                marker = leases / f"{self.owner}.{self.key}{suffix}"
                marker.touch()
                self.assertEqual((await api.delete(self.session)).status_code, 409)
                self.assertTrue(folder.is_dir())
                self.assertTrue(originals.is_dir())
                marker.unlink()
            (await api.delete(self.session)).raise_for_status()
        self.assertFalse(folder.exists())
        self.assertFalse(originals.exists())

    async def test_session_directory_links_are_not_followed(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "secret").write_bytes(b"outside")
        for local in (True, False):
            with self.subTest(local=local):
                api, _, folder = await self.connect(local)
                (await api.put(self.session)).raise_for_status()
                link = folder / "link"
                if os.name == "nt":
                    import _winapi
                    _winapi.CreateJunction(str(outside), str(link))
                else:
                    link.symlink_to(outside, target_is_directory=True)
                self.assertEqual((await api.get(self.session + "/file?path=link/secret")).status_code, 403)
                malicious = await api.put(self.session + "/file", json={**self.body, "path": "link/new"})
                self.assertEqual(malicious.status_code, 403)
                (await api.delete(self.session)).raise_for_status()
                self.assertFalse((outside / "new").exists())
                self.assertEqual((outside / "secret").read_bytes(), b"outside")
