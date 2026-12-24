"""工作区二进制查询、权限边界与单段下载。"""

import io
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from urllib.parse import quote
from uuid import uuid4

import httpx
from fastapi import Request
from starlette.requests import ClientDisconnect

from filesystem_service.app import create_app
from filesystem_service.binary import open_binary, prepare_download, read_chunks, stream_response
from filesystem_service.contracts import WorkspaceError
from filesystem_service.files import WorkspaceFiles
from filesystem_service.images import MAX_SOURCE_BYTES


class WorkspaceBinaryTests(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.owner, self.key = uuid4(), uuid4()
        self.project = f"/workspaces/{self.owner}/{self.key}"
        self.session = f"/sessions/{self.owner}/{self.key}"

    async def connect(self, *, local: bool = False) -> tuple[httpx.AsyncClient, Path, Path]:
        root = self.root / ("local" if local else "cloud")
        app = create_app(root, "test", local=local)
        await self.enterAsyncContext(app.router.lifespan_context(app))
        api = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://test",
            headers={"Authorization": "Bearer test"},
        ))
        self.assertEqual((await api.get(self.session + "/files?details=true")).json(), [])
        (await api.put(self.project)).raise_for_status()
        (await api.put(self.session)).raise_for_status()
        key = Path(str(self.owner)) / str(self.key)
        project = (root / "projects" if local else root) / key
        session = root / ("sessions" if local else ".sessions") / key
        return api, project, session

    async def test_metadata_and_workspace_permissions(self) -> None:
        for local in (True, False):
            api, project, session = await self.connect(local=local)
            for base, directory in ((self.project, project), (self.session, session)):
                for name in ("memory", "user_upload", "角色"):
                    (directory / name).mkdir(exist_ok=True)
                    (directory / name / "data").write_bytes(b"\x00\xff\x80")
                entries = (await api.get(base + "/files?details=true")).raise_for_status().json()
                expected = ["memory", "角色"] if directory == project else ["角色"]
                self.assertEqual([e["name"] for e in entries], expected)
                self.assertIsNone(entries[-1]["size"])
                self.assertFalse(entries[-1]["permissions"]["download"])
                self.assertTrue(entries[-1]["permissions"]["create"])
                params = {"path": "角色/data"}
                item = (await api.get(base + "/file-info", params=params)).raise_for_status().json()
                details = await api.get(base + "/files", params={"details": True, "path": "角色"})
                self.assertEqual(details.json(), [item])
                self.assertEqual(item["size"], 3)
                self.assertEqual(item["media_type"], "application/octet-stream")
                self.assertEqual(item["role"], "regular")
                self.assertTrue(item["permissions"]["download"])
                protected = ["USER_UPLOAD", "user_upload"]
                if directory == session:
                    protected.extend(["memory", "MEMORY"])
                # NTFS 上启用了 8.3 短名称的卷能通过此别名访问同一目录。
                if os.name == "nt" and (directory / "USER_U~1").is_dir():
                    protected.append("USER_U~1")
                for name in protected:
                    listing = await api.get(base + "/files", params={"details": True, "path": name})
                    self.assertEqual(listing.status_code, 403)
                    for route in ("/download", "/file-info"):
                        result = await api.get(base + route, params={"path": name + "/data"})
                        self.assertEqual(result.status_code, 403)
            memory = {"path": "memory/data"}
            item = (await api.get(self.project + "/file-info", params=memory)).json()
            self.assertEqual(item["role"], "memory")
            self.assertFalse(item["permissions"]["delete"])
            self.assertFalse(item["permissions"]["move"])
            self.assertEqual((await api.get(self.project + "/download", params=memory)).content, b"\x00\xff\x80")

    async def test_range_headers_and_changed_file(self) -> None:
        api, _, session = await self.connect()
        name = "角色 模型.glb"
        target = session / name
        target.write_bytes(b"0123456789")
        url = self.session + "/download"
        params = {"path": name}
        info = (await api.get(self.session + "/file-info", params=params)).json()
        head = await api.head(url, params=params)
        self.assertEqual((head.status_code, head.content, head.headers["content-length"]), (200, b"", "10"))
        tag = head.headers["etag"]
        self.assertEqual(tag, f'"{info["version"]}"')
        self.assertIn(quote(name), head.headers["content-disposition"])
        self.assertEqual(head.headers["accept-ranges"], "bytes")
        cases = (("0-0", b"0"), ("7-", b"789"), ("-2", b"89"), ("8-100", b"89"), ("-15", b"0123456789"))
        for value, expected in cases:
            result = await api.get(url, params=params, headers={"Range": "bytes=" + value, "If-Range": tag})
            self.assertEqual((result.status_code, result.content), (206, expected))
            self.assertEqual(result.headers["content-length"], str(len(expected)))
        headers = {"Range": "bytes=3-4", "If-Range": head.headers["last-modified"]}
        subset = await api.head(url, params=params, headers=headers)
        self.assertEqual(subset.headers["content-range"], "bytes 3-4/10")
        self.assertEqual(subset.headers["content-length"], "2")
        self.assertEqual(subset.content, b"")
        target.write_bytes(b"updated")
        changed = await api.get(url, params=params, headers={"Range": "bytes=0-1", "If-Range": tag})
        self.assertEqual((changed.status_code, changed.content), (200, b"updated"))
        self.assertNotEqual(changed.headers["etag"], tag)
        self.assertNotIn("content-range", changed.headers)

    async def test_invalid_or_empty_ranges(self) -> None:
        api, project, _ = await self.connect()
        target = project / "test"
        target.write_bytes(b"012")
        url = self.project + "/download?path=test"
        for value in ("-", "-0", "3-", "2-1", "0-0,2-2", "x", "1", "9" * 5000 + "-"):
            response = await api.get(url, headers={"Range": "bytes=" + value})
            self.assertEqual((response.status_code, response.content), (416, b""))
            self.assertEqual(response.headers["content-range"], "bytes */3")
        result = await api.get(url, headers=[("Range", "bytes=0-0"), ("Range", "bytes=1-1")])
        self.assertEqual(result.status_code, 416)
        target.write_bytes(b"")
        self.assertEqual((await api.get(url)).status_code, 200)
        result = await api.get(url, headers={"Range": "bytes=-1"})
        self.assertEqual(result.status_code, 416)
        self.assertEqual(result.headers["content-range"], "bytes */0")

    async def test_preview_limits_transferred_bytes_without_loading_whole_file(self) -> None:
        api, project, _ = await self.connect(local=True)
        with (project / "big.glb").open("wb") as file:
            file.seek(MAX_SOURCE_BYTES)
            file.write(b"last")
        url = self.project + "/download?path=big.glb"
        preview = url + "&preview=true"
        self.assertEqual((await api.get(preview)).status_code, 413)
        head = (await api.head(preview)).raise_for_status()
        self.assertEqual(head.headers["content-length"], str(MAX_SOURCE_BYTES + 4))
        tail = await api.get(preview, headers={"Range": "bytes=-4"})
        self.assertEqual((tail.status_code, tail.content), (206, b"last"))
        stale = await api.get(preview, headers={"Range": "bytes=-4", "If-Range": '"old"'})
        self.assertEqual(stale.status_code, 413)
        # 不经 ASGITransport 的整包缓冲，直接验证大文件下载和提前退出。
        with (project / "big.glb").open("rb") as stream:
            result = prepare_download(stream, "big.glb", {})
            self.assertEqual(result.length, MAX_SOURCE_BYTES + 4)
            chunks = read_chunks(stream, result.length)
            self.assertEqual(len(await anext(chunks)), 64 * 1024)
            await chunks.aclose()
            self.assertTrue(stream.closed)

    async def test_unsafe_paths_links_and_replaced_file(self) -> None:
        api, project, _ = await self.connect()
        target = project / "file"
        target.write_bytes(b"file")
        (project / "directory").mkdir()
        hidden = self.root / "private"
        hidden.write_bytes(b"private")
        os.link(hidden, project / "linked")
        for path, status in (("linked", 403), ("../../private", 422), ("C:/private", 422), ("missing", 404)):
            for suffix in ("/download", "/file-info"):
                result = await api.get(self.project + suffix, params={"path": path})
                self.assertEqual(result.status_code, status)
        entries = (await api.get(self.project + "/files?details=true")).json()
        self.assertEqual([entry["name"] for entry in entries], ["directory", "file"])
        self.assertEqual((await api.get(self.project + "/download?path=directory")).status_code, 422)
        if os.name != "nt":
            (project / "shortcut").symlink_to(hidden)
            self.assertEqual((await api.get(self.project + "/download?path=shortcut")).status_code, 403)
        files = WorkspaceFiles(project.parents[1], str(self.owner), self.key, Lock())
        replacement = project / "other"
        replacement.write_bytes(b"other")
        with patch("filesystem_service.binary.os.fstat", return_value=replacement.stat()):
            with self.assertRaises(WorkspaceError) as ctx:
                open_binary(files, "file")
            self.assertEqual(ctx.exception.status, 409)
        with open_binary(files, "file") as stream:
            self.assertFalse(files.lock.locked())
            self.assertEqual(stream.read(), b"file")

    async def test_stream_closes_on_truncation_and_disconnect(self) -> None:
        stream = io.BytesIO(b"x" * 80000)
        chunks = read_chunks(stream, 81000)
        self.assertEqual(len(await anext(chunks)), 64 * 1024)
        self.assertEqual(len(await anext(chunks)), 80000 - 64 * 1024)
        with self.assertRaises(OSError):
            await anext(chunks)
        self.assertTrue(stream.closed)
        target = self.root / "mesh.obj"
        target.write_bytes(b"mesh")
        scope = {"type": "http", "method": "GET", "headers": [], "asgi": {"spec_version": "2.4"}}
        for failures in ([OSError()], [None, OSError()]):
            with target.open("rb") as opened:
                response = stream_response(opened, target.name, Request(scope))
                with self.assertRaises(ClientDisconnect):
                    await response(scope, AsyncMock(), AsyncMock(side_effect=failures))
                self.assertTrue(opened.closed)
