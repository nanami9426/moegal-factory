"""在临时工作区验证普通文件操作、流式上传与原件保护。"""

import asyncio
import errno
import os
import sys
from collections.abc import AsyncIterator
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import MagicMock, patch
from uuid import uuid4

import httpx

from filesystem_service.app import create_app
from filesystem_service.contracts import Kind, file_version
from filesystem_service.disk import WorkspaceError
from filesystem_service.disk_operations import apply_operation, open_regular_file
from filesystem_service.files import upload_folder
from filesystem_service.uploads import MAX_UPLOAD


class DiskOperationsTests(TestCase):
    def test_container_operations_without_gateway_or_schema(self) -> None:
        """从沙箱挂载布局直接调用磁盘层，错误参数不能触发移动或递归删除。"""
        root = Path(self.enterContext(TemporaryDirectory()))
        uploads = root / "user_upload"
        uploads.mkdir()
        (uploads / "mesh.bin").write_bytes(b"mesh")
        apply_operation(root, uploads, action="mkdir", path="models")
        apply_operation(root, uploads, action="copy", path="user_upload/mesh.bin", destination="models/a")
        for operation, status in (
            (dict(action="unexpected", path="models", destination="moved"), 422),
            (dict(action="delete", path="models", recursive="false"), 422),
            (dict(action="delete", path="models"), 409),
            (dict(action="move", path="models/a", destination="memory/a"), 403),
            (dict(action="delete", path="user_upload/mesh.bin"), 403),
            (dict(action="copy", path="models/a", destination="../outside"), 422),
        ):
            with self.subTest(operation=operation), self.assertRaises(WorkspaceError) as error:
                apply_operation(root, uploads, **operation)
            self.assertEqual(error.exception.status, status)
        with open_regular_file(root / "models/a") as stream:
            self.assertEqual(stream.read(), b"mesh")
        apply_operation(root, uploads, action="delete", path="models", recursive=True)
        self.assertEqual((uploads / "mesh.bin").read_bytes(), b"mesh")


class WorkspaceOperationsTests(IsolatedAsyncioTestCase):
    async def connect(self, local: bool, kind: Kind = "session") -> None:
        """创建隔离的账号和工作区，并使用服务真实 HTTP 路由。

        Args:
            local: 是否采用 Windows 本机布局。
            kind: 普通聊天或项目。
        """
        root = Path(self.enterContext(TemporaryDirectory()))
        self.app = create_app(root, "test", local=local)
        await self.enterAsyncContext(self.app.router.lifespan_context(self.app))
        owner, key = uuid4(), uuid4()
        route = "sessions" if kind == "session" else "workspaces"
        url = f"http://test/{route}/{owner}/{key}"
        self.api = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(self.app), base_url=url,
            headers={"Authorization": "Bearer test"},
        ))
        (await self.api.put(url)).raise_for_status()
        base = root / (f"{kind}s" if local else ".sessions" if kind == "session" else "")
        self.folder = base / str(owner) / str(key)
        self.originals = self.folder / "user_upload" if local else upload_folder(root, kind, owner, key)

    async def change(self, action: str, path: str, destination: str | None = None,
                     *, status: int = 204, **options: str | bool) -> None:
        body = {"action": action, "path": path, "destination": destination, **options}
        result = await self.api.post("file-operations", json=body)
        self.assertEqual(result.status_code, status, (body, result.text))

    async def put_file(self, path: str, content: bytes | AsyncIterator[bytes],
                       *, size: int, status: int = 201) -> None:
        result = await self.api.post("files", params={"path": path, "size": size}, content=content)
        self.assertEqual(result.status_code, status, result.text)

    async def test_directories_files_and_versions(self) -> None:
        for local in (True, False):
            for kind in ("project", "session"):
                with self.subTest(local=local, kind=kind):
                    await self.connect(local, kind)
                    await self.change("mkdir", "模型")
                    await self.change("mkdir", "模型", status=409)
                    await self.change("mkdir", "模型/材质")
                    await self.put_file("模型/材质/a.bin", b"\x00\xff", size=2)
                    path = self.folder / "模型/材质/a.bin"
                    version = file_version(path.stat())
                    await self.change("rename", "模型/材质/a.bin", "模型/b.bin", status=422)
                    await self.change("rename", "模型/材质/a.bin", "模型/材质/b.bin", expected_version=version)
                    await self.change("copy", "模型", "副本")
                    self.assertEqual((self.folder / "副本/材质/b.bin").read_bytes(), b"\x00\xff")
                    await self.change("move", "模型/材质/b.bin", "副本/材质/b.bin", status=409)
                    await self.change("move", "模型/材质/b.bin", "b.bin")
                    await self.change("move", "副本", "模型/副本")
                    await self.change("copy", "模型", "模型/材质/循环", status=409)
                    await self.change("move", "模型", "模型/循环", status=409)
                    await self.change("delete", "模型/材质")
                    await self.change("delete", "模型", status=409)
                    await self.change("delete", "模型", recursive=True)
                    self.assertFalse((self.folder / "模型").exists())
                    await self.change("delete", "b.bin", status=409, expected_version="stale")
                    self.assertEqual((self.folder / "b.bin").read_bytes(), b"\x00\xff")
                    await self.change("delete", "b.bin")
                    self.assertEqual(list(self.folder.iterdir()), [])

    async def test_only_copy_one_original_to_an_ordinary_path(self) -> None:
        for local in (True, False):
            for kind in ("project", "session"):
                with self.subTest(local=local, kind=kind):
                    await self.connect(local, kind)
                    self.originals.mkdir(parents=True)
                    original = self.originals / "mesh.glb"
                    original.write_bytes(b"source")
                    await self.change("copy", "user_upload/mesh.glb", "mesh.glb")
                    await self.change("copy", "user_upload/mesh.glb", "mesh.glb", status=409)
                    await self.change("copy", "user_upload", "directory", status=403)
                    await self.change("copy", "user_upload/part/a", "part", status=403)
                    await self.change("copy", "memory/note", "note", status=403)
                    for name in ("memory", "MeMoRy", "user_upload", "USER_UPLOAD"):
                        await self.change("mkdir", name, status=403)
                        await self.put_file(f"{name}/data", b"x", size=1, status=403)
                        await self.change("delete", name, recursive=True, status=403)
                        await self.change("move", f"{name}/mesh.glb", "out", status=403)
                        await self.change("copy", "mesh.glb", f"{name}/new", status=403)
                        await self.change("rename", name, "out", status=403)
                    self.assertEqual(original.read_bytes(), b"source")
                    self.assertEqual((self.folder / "mesh.glb").read_bytes(), b"source")

    async def test_invalid_paths_links_and_nonexistent_parents(self) -> None:
        await self.connect(True)
        for path in ("", ".", "..", "/root", "a/../outside", "a/./b", "a//b", "a\\b", "C:/path", "nul", "a."):
            await self.change("delete", path, recursive=True, status=422)
            await self.put_file(path, b"", size=0, status=422)
        await self.put_file("absent/file", b"", size=0, status=404)
        await self.change("mkdir", "absent/sub", status=404)
        await self.change("mkdir", "tree")
        source = self.folder / "tree/keep"
        source.write_bytes(b"ok")
        os.link(source, self.folder / "tree/hardlink")
        await self.change("copy", "tree", "out", status=403)
        await self.change("move", "tree", "out", status=403)
        await self.change("delete", "tree", recursive=True, status=403)
        self.assertEqual(source.read_bytes(), b"ok")
        self.assertEqual(list(self.folder.iterdir()), [self.folder / "tree"])

    async def test_directory_links_block_upload_and_recursive_operations(self) -> None:
        await self.connect(False, "project")
        await self.change("mkdir", "tree")
        external = self.folder.parent / "external"
        external.mkdir()
        link = self.folder / "tree/link"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(external), str(link))
        else:
            link.symlink_to(external, target_is_directory=True)
        await self.put_file("tree/link/file", b"", size=0, status=403)
        await self.change("copy", "tree", "out", status=403)
        await self.change("delete", "tree", recursive=True, status=403)
        self.assertEqual(list(external.iterdir()), [])

    async def test_upload_size_and_cloud_limit(self) -> None:
        await self.connect(False)
        await self.put_file("a", b"", size=-1, status=422)
        await self.put_file("a", b"", size=MAX_UPLOAD + 1, status=413)
        await self.put_file("a", b"short", size=6, status=422)
        await self.put_file("a", b"long", size=2, status=422)
        self.assertEqual(list(self.folder.iterdir()), [])
        await self.put_file("a", b"", size=0)
        await self.put_file("a", b"x", size=1, status=409)
        self.assertEqual((self.folder / "a").read_bytes(), b"")

        async def chunks() -> AsyncIterator[bytes]:
            block = b"z" * (1024 * 1024)
            for _ in range(33):
                yield block

        await self.connect(True)
        await self.put_file("large.bin", chunks(), size=33 * 1024 * 1024)
        self.assertEqual((self.folder / "large.bin").stat().st_size, 33 * 1024 * 1024)
        self.assertFalse(self.originals.exists())

    async def test_partial_upload_is_never_published_or_kept(self) -> None:
        await self.connect(True)
        started = asyncio.Event()
        finish = asyncio.Event()

        async def chunks() -> AsyncIterator[bytes]:
            yield b"x"
            started.set()
            await finish.wait()
            yield b"y"

        task = asyncio.create_task(self.put_file("file", chunks(), size=2))
        await asyncio.wait_for(started.wait(), timeout=5)
        self.assertFalse((self.folder / "file").exists())
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(list(self.folder.iterdir()), [])

        started.clear()
        task = asyncio.create_task(self.put_file("file", chunks(), size=2, status=409))
        await asyncio.wait_for(started.wait(), timeout=5)
        (self.folder / "file").write_bytes(b"created in Windows")
        finish.set()
        await task
        self.assertEqual((self.folder / "file").read_bytes(), b"created in Windows")

    async def test_disk_full_rolls_back_partial_tree_and_upload(self) -> None:
        await self.connect(False)
        await self.change("mkdir", "tree")
        await self.put_file("tree/a", b"a", size=1)
        await self.put_file("tree/b", b"b", size=1)
        with patch("filesystem_service.disk_operations.os.fsync", side_effect=[None, OSError(errno.EDQUOT, "quota")]):
            await self.change("copy", "tree", "partial", status=413)
        with patch("filesystem_service.operations.os.fsync", side_effect=OSError(errno.ENOSPC, "full")):
            await self.put_file("file", b"x", size=1, status=413)
        self.assertEqual(list(self.folder.iterdir()), [self.folder / "tree"])
        self.assertEqual((self.folder / "tree/a").read_bytes(), b"a")

    async def test_background_lease_blocks_file_changes(self) -> None:
        await self.connect(False)
        self.app.state.quota_url = "http://node"
        leases = self.app.state.root / ".sessions/.leases"
        leases.mkdir()
        (leases / f"{self.folder.parent.name}.{self.folder.name}.job.active").touch()
        with (
            patch.dict(sys.modules, {"fcntl": MagicMock()}) if os.name == "nt" else nullcontext(),
            patch("filesystem_service.locking.os.path.ismount", return_value=True),
        ):
            await self.put_file("a", b"x", size=1, status=409)
            await self.change("mkdir", "dir", status=409)
        self.assertEqual(list(self.folder.iterdir()), [])
