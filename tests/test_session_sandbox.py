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
