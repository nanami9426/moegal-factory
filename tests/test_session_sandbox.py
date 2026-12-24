"""验证持久会话在沙箱节点的配额、挂载和租约；真实 Docker 见节点 smoke。"""

import asyncio
import hashlib
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import httpx
from fastapi import HTTPException

from sandbox_service.app import Command, Coordinator, app
from sandbox_service.workspace import Workspace


class SessionSandboxTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch("sandbox_service.app.STATE", root))
        self.enterContext(patch.object(os, "chown", create=True))
        self.enterContext(patch.object(os, "fchown", create=True))
        if os.name == "nt":
            self.enterContext(patch.dict(sys.modules, {"fcntl": Mock(LOCK_EX=2, LOCK_NB=4)}))
        self.owner = str(uuid4())
        self.session = uuid4()
        self.scope = Workspace(root, self.owner, "session", str(self.session))
        self.project = Workspace(root, self.owner, "project", str(self.session))
        self.runtime = Mock(
            config=SimpleNamespace(root=root, foreground_slots=2, background_slots=1, background_seconds=60),
            uid=812, gid=812,
        )
        self.runtime.workspace.return_value = self.scope
        self.runtime.quota.side_effect = self.quota
        self.runtime.create = AsyncMock(return_value="container")
        self.runtime.execute = AsyncMock(return_value={"exit_code": 0, "status": "completed"})
        self.runtime.workspace_file = AsyncMock(return_value={"status": 200, "result": []})
        self.runtime.service.kill_sandbox = AsyncMock()
        self.node = self.start_node()
        self.enterContext(patch.object(app.state, "manager", self.node, create=True))
        self.enterContext(patch.object(app.state, "token", "test", create=True))

    def start_node(self) -> Coordinator:
        node = Coordinator(self.runtime)
        self.addCleanup(node.db.close)
        self.addCleanup(node.quota_db.close)
        self.addAsyncCleanup(node.jobs.shutdown)
        return node

    @staticmethod
    def quota(db: sqlite3.Connection, workspace: Workspace, *, create_session: bool = False) -> None:
        workspace.prepare(812, 812, create_session=create_session)
        workspace.quota_number(db)

    async def open_turn(self, *, project: bool = False) -> tuple[httpx.AsyncClient, str, dict]:
        client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://node", headers={"Authorization": "Bearer test"},
        ))
        turn = str(uuid4())
        body = {"session": str(self.session)}
        if project:
            self.project.directory.mkdir(parents=True)
            self.runtime.workspace.return_value = self.project
            body["project"] = self.project.key
        self.runtime.containers.return_value = ["container"]
        self.runtime.inspect.return_value = "checked-container"
        await self.node.run(self.owner, turn, str(uuid4()), Command(command="pwd", **body))
        self.runtime.containers.return_value = []
        self.runtime.inspect.reset_mock()
        return client, turn, {**body, "action": "list_directory", "path": ""}

    async def test_turn_files_require_authorized_live_binding_and_exclusive_marker(self) -> None:
        client, turn, body = await self.open_turn()
        url = f"/turns/{self.owner}/{turn}/files"
        self.assertIn("turn_files", (await client.get("/health")).json()["capabilities"])
        unauthenticated = await client.post(url, json=body, headers={"Authorization": ""})
        self.assertEqual(unauthenticated.status_code, 401)
        for endpoint, changes in (
            (f"/turns/{uuid4()}/{turn}/files", {}),
            (f"/turns/{self.owner}/{uuid4()}/files", {}),
            (url, {"session": str(uuid4())}),
            (url, {"session": None}),
            (url, {"project": self.project.key}),
        ):
            self.assertEqual((await client.post(endpoint, json=body | changes)).status_code, 404)
        for changes in ({"kind": "project"}, {"action": "run_command"}, {"action": "read_binary", "length": 4097}):
            self.assertEqual((await client.post(url, json=body | changes)).status_code, 422)
        self.scope.busy.unlink()
        self.assertEqual((await client.post(url, json=body)).status_code, 409)
        self.scope.busy.write_text(str(uuid4()))
        self.assertEqual((await client.post(url, json=body)).status_code, 409)
        self.scope.busy.write_text(turn)
        self.node.db.execute("UPDATE turns SET upload_source='mismatch' WHERE turn=?", (turn,))
        self.assertEqual((await client.post(url, json=body)).status_code, 409)
        self.node.db.execute("UPDATE turns SET upload_source=?, sid=NULL WHERE turn=?", (str(self.scope.uploads), turn))
        self.assertEqual((await client.post(url, json=body)).status_code, 410)
        self.node.db.execute("UPDATE turns SET sid='container',started=started-301 WHERE turn=?", (turn,))
        self.assertEqual((await client.post(url, json=body)).status_code, 410)
        self.runtime.inspect.assert_not_called()
        self.runtime.workspace_file.assert_not_awaited()

    async def test_turn_files_use_checked_container_without_charging_command_quota(self) -> None:
        client, turn, body = await self.open_turn(project=True)
        url = f"/turns/{self.owner}/{turn}/files"
        # 同一个项目的其他聊天也不能使用当前轮次。
        wrong = await client.post(url, json=body | {"session": str(uuid4())})
        self.assertEqual(wrong.status_code, 404)
        path = "角色/头模.glb"
        request = body | {"path": path, "action": "read_binary", "length": 12, "offset": 3}
        result = {"hex": "010203"}
        self.runtime.workspace_file.return_value = {"status": 200, "result": result}
        self.assertEqual((await client.post(url, json=request)).json(), result)
        self.runtime.inspect.assert_called_once_with(
            turn, "container", self.project.directory, uploads=str(self.project.uploads),
        )
        self.runtime.workspace_file.assert_awaited_once_with("checked-container", {
            **request, "kind": "project", "content": None, "expected_version": None, "operation": None,
        })
        self.runtime.workspace_file.return_value = {"status": 403, "detail": "上传原件只读。"}
        denied = await client.post(url, json=body | {"action": "write_file", "path": "user_upload/raw", "content": "x"})
        self.assertEqual((denied.status_code, denied.json()), (403, {"detail": "上传原件只读。"}))
        self.assertTrue(self.project.busy.exists())
        self.assertEqual(self.node.db.execute("SELECT count(*) FROM calls").fetchone()[0], 1)
        self.runtime.create.assert_awaited_once()
        self.runtime.execute.assert_awaited_once()
        await self.node.close(self.owner, turn)
        self.assertEqual((await client.post(url, json=request)).status_code, 410)

    async def test_turn_files_never_run_in_temporary_or_unverified_container(self) -> None:
        client, turn, body = await self.open_turn()
        self.runtime.workspace.return_value = None
        anonymous = str(uuid4())
        self.runtime.containers.return_value = ["temporary"]
        await self.node.run(self.owner, anonymous, str(uuid4()), Command(command="pwd"))
        self.runtime.containers.return_value = []
        url = f"/turns/{self.owner}/{anonymous}/files"
        self.assertEqual((await client.post(url, json=body | {"session": None})).status_code, 409)
        self.runtime.workspace.return_value = self.scope
        self.runtime.inspect.side_effect = RuntimeError("unexpected mounts")
        rejected = await client.post(f"/turns/{self.owner}/{turn}/files", json=body)
        self.assertEqual(rejected.status_code, 503)
        self.assertNotIn("unexpected mounts", rejected.text)
        self.runtime.workspace_file.assert_not_awaited()

    async def test_turn_file_management_requires_matching_operation_and_no_background_mount(self) -> None:
        client, turn, body = await self.open_turn()
        url = f"/turns/{self.owner}/{turn}/files"
        manage = body | {"action": "manage_file", "path": "out"}
        self.assertEqual((await client.post(url, json=manage)).status_code, 422)
        wrong = manage | {"operation": {"action": "delete", "path": "other"}}
        self.assertEqual((await client.post(url, json=wrong)).status_code, 422)
        valid = manage | {"operation": {"action": "mkdir", "path": "out"}}
        job = self.scope.job_marker(str(uuid4()))
        job.touch()
        self.assertEqual((await client.post(url, json=valid)).status_code, 409)
        self.runtime.workspace_file.assert_not_awaited()
        self.assertEqual((await client.post(url, json=body)).json(), [])
        job.unlink()
        self.runtime.workspace_file.return_value = {"status": 200, "result": {}}
        self.assertEqual((await client.post(url, json=valid)).json(), {})
        self.assertEqual(self.runtime.workspace_file.await_args.args[1]["kind"], "session")

    async def test_cancel_turn_file_retires_container_before_releasing_marker(self) -> None:
        client, turn, body = await self.open_turn()
        base = f"/turns/{self.owner}/{turn}"
        working, killing, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def pause_worker(container: str, request: dict) -> None:
            working.set()
            await asyncio.Future()

        async def stop_container(sid: str) -> None:
            killing.set()
            await stopped.wait()

        self.runtime.workspace_file.side_effect = pause_worker
        self.runtime.service.kill_sandbox.side_effect = stop_container
        manage = body | {"action": "manage_file", "path": "out", "operation": {"action": "mkdir", "path": "out"}}
        pending = asyncio.create_task(client.post(base + "/files", json=manage))
        await asyncio.wait_for(working.wait(), timeout=3)
        self.assertEqual((await client.post(base + "/files", json=body)).status_code, 409)
        self.assertEqual((await client.get(base + "/image?path=test.png")).status_code, 409)
        command = {"session": str(self.session), "command": "pwd"}
        conflict = await client.put(base + f"/commands/{uuid4()}", json=command)
        self.assertEqual(conflict.status_code, 409)
        closing = asyncio.create_task(client.delete(base))
        await asyncio.wait_for(killing.wait(), timeout=3)
        self.assertTrue(self.scope.busy.exists())
        self.assertIn(turn, self.node.tasks)
        stopped.set()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertEqual((await closing).status_code, 204)
        self.assertFalse(self.scope.busy.exists())
        self.assertNotIn(turn, self.node.tasks)

    async def test_turn_file_runtime_failure_retires_without_exposing_stderr(self) -> None:
        failures = ((RuntimeError("private"), 503), (TimeoutError("private"), 503), (OverflowError("private"), 413))
        for exc, status in failures:
            client, turn, body = await self.open_turn()
            self.runtime.workspace_file.side_effect = exc
            result = await client.post(f"/turns/{self.owner}/{turn}/files", json=body)
            self.assertEqual(result.status_code, status)
            self.assertNotIn("private", result.text)
            self.assertFalse(self.scope.busy.exists())
            self.assertEqual(self.node.row(turn)["closed"], 1)

    def test_session_and_project_ids_use_independent_paths_and_quota(self) -> None:
        db = self.node.quota_db
        self.assertEqual(self.project.quota_number(db), 10001)
        self.assertEqual(self.scope.quota_number(db), 10002)
        self.assertEqual(self.project.quota_number(db), 10001)
        self.assertNotEqual(self.project.directory, self.scope.directory)
        self.assertNotEqual(self.project.uploads, self.scope.uploads)
        self.assertNotEqual(self.project.lease, self.scope.lease)
        with self.assertRaises(FileNotFoundError):
            self.project.prepare(812, 812, create_session=True)

    async def test_quota_credential_cannot_create_or_resurrect_workspaces(self) -> None:
        auth = {"Authorization": "Bearer " + hashlib.sha256(b"quota/test").hexdigest()}
        url = f"/session-quota/{self.owner}/{self.session}"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://node") as client:
            self.assertEqual((await client.put(url)).status_code, 401)
            self.assertEqual((await client.get("/health", headers=auth)).status_code, 401)
            self.assertEqual((await client.put(url, headers=auth)).status_code, 404)
            self.assertFalse(self.scope.directory.exists())
            self.scope.directory.mkdir(parents=True)
            self.assertEqual((await client.put(url, headers=auth)).status_code, 204)
            self.scope.directory.rmdir()
            removed = self.scope.base / ".removed" / self.owner / str(self.session)
            removed.parent.mkdir(parents=True)
            removed.touch()
            self.assertEqual((await client.put(url, headers=auth)).status_code, 404)
        with self.assertRaises(FileNotFoundError):
            self.node.acquire(self.scope, str(uuid4()))
        self.assertFalse(self.scope.directory.exists())
        self.assertFalse(self.scope.busy.exists())

    def test_lease_is_not_visible_before_fsync(self) -> None:
        for background in (False, True):
            turn = str(uuid4())
            marker = self.scope.job_marker(turn) if background else self.scope.busy

            def interrupt(fd: int) -> None:
                self.assertFalse(self.scope.busy.exists())
                self.assertFalse(list(self.scope.lease.parent.glob("*.job.*")))
                raise OSError("interrupted")

            with patch("sandbox_service.app.os.fsync", side_effect=interrupt), self.assertRaises(OSError):
                self.node.acquire(self.scope, turn, background=background)
            self.assertFalse(marker.exists())
            # 强杀可能留下尚未发布的临时文件，下一轮仍能正常登记。
            self.scope.lease.with_name(self.scope.lease.name + ".pending").touch()
            self.node.acquire(self.scope, turn, background=background)
            self.assertEqual(marker.read_text(), turn)
            marker.unlink()

    async def test_recovery_only_clears_unclaimed_empty_markers(self) -> None:
        turn = str(uuid4())
        self.scope.busy.touch()
        self.project.busy.touch()
        other = Workspace(self.scope.root, self.owner, "session", str(uuid4()))
        other.busy.write_text("unrelated")
        self.node.db.execute(
            "INSERT INTO turns(turn,owner,session,started) VALUES(?,?,?,?)",
            (turn, self.owner, str(self.session), time.time()),
        )
        self.runtime.containers.return_value = []
        node = self.start_node()
        await node.reap(recovery=True)
        self.assertFalse(self.project.busy.exists())
        self.assertTrue(self.scope.busy.exists())
        node.db.execute("UPDATE turns SET started=started-360 WHERE turn=?", (turn,))
        await node.reap()
        self.assertFalse(self.scope.busy.exists())
        self.assertEqual(other.busy.read_text(), "unrelated")

    async def test_cancel_during_provisioning_keeps_lease_until_expiry(self) -> None:
        started = asyncio.Event()

        async def provisioning(*args: object, **kwargs: object) -> None:
            started.set()
            await asyncio.Future()

        job = str(uuid4())
        jobs = self.node.jobs
        self.runtime.create.side_effect = provisioning
        self.runtime.containers.return_value = []
        jobs.submit(self.owner, str(self.session), job, None, "pwd", "检查目录")
        await asyncio.wait_for(started.wait(), timeout=3)
        await jobs.cancel(self.owner, job)
        self.assertEqual(jobs.status(self.owner, job)["state"], "cancelled")
        self.assertTrue(self.scope.job_marker(job).exists())
        self.assertEqual(jobs.row(self.owner, job)["cleanup"], 1)
        elapsed = self.runtime.config.background_seconds + 181
        self.node.db.execute("UPDATE jobs SET admitted=admitted-? WHERE id=?", (elapsed, job))
        await jobs.collect()
        self.assertFalse(self.scope.job_marker(job).exists())
        self.assertEqual(jobs.row(self.owner, job)["cleanup"], 0)

    async def test_same_workspace_for_new_turns_and_background_jobs(self) -> None:
        session = str(self.session)
        current, next_turn, job = (str(uuid4()) for _ in range(3))
        command = Command(session=self.session, command="pwd")
        self.runtime.containers.return_value = ["container"]
        await self.node.run(self.owner, current, str(uuid4()), command)
        self.assertTrue(self.scope.busy.exists())
        self.assertTrue(self.scope.uploads.is_dir())
        self.assertTrue(self.scope.directory.is_dir())
        self.runtime.create.assert_awaited_once_with(current, self.scope.directory, uploads=str(self.scope.uploads))
        with self.assertRaises(HTTPException) as ctx:
            await self.node.run(self.owner, next_turn, str(uuid4()), command)
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.headers, {"Retry-After": "2"})
        self.runtime.containers.side_effect = [["container"], [], []]
        self.node.jobs.submit(self.owner, session, job, None, "pwd", "检查持久目录")
        await self.node.jobs.workers[job]
        self.runtime.create.assert_awaited_with("job-" + job, self.scope.directory, 180, uploads=self.scope.uploads)
        self.assertEqual(self.node.jobs.status(self.owner, job)["state"], "completed")
        self.assertFalse(self.scope.job_marker(job).exists())
        self.assertTrue(self.scope.busy.exists())
        self.runtime.containers.side_effect = None
        self.runtime.containers.return_value = []
        await self.node.close(self.owner, current)
        self.assertFalse(self.scope.busy.exists())
        self.runtime.containers.return_value = ["container"]
        await self.node.run(self.owner, next_turn, str(uuid4()), command)
        self.runtime.create.assert_awaited_with(next_turn, self.scope.directory, uploads=str(self.scope.uploads))
        self.runtime.containers.return_value = []
        await self.node.close(self.owner, next_turn)
        self.assertTrue(self.scope.directory.is_dir())
