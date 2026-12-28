"""桌面宿主协议测试。使用独立的 SQLite 和真实子进程，无需 Windows 图形会话。"""

import asyncio
import json
import os
import socket
import sys
import unittest
from collections.abc import AsyncIterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

import httpx

from moegal_factory.app import create_app
from moegal_factory.desktop import DesktopControl
from moegal_factory.profiles import ROOT
from tests.services import local_settings, sign_in


class DesktopActivity(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        # 任务状态由测试逐步切换，避免后台轮询在两个断言之间抢先推进任务。
        self.enterContext(patch("moegal_factory.app.monitor_jobs", return_value=None))
        app = create_app(local_settings(Path(temp.name)))
        self.control = DesktopControl(app)
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(self.control), base_url="http://127.0.0.1:5000",
        ))
        await sign_in(self.client, True)
        self.sessions = app.state.sessions

    async def test_exit_is_not_an_http_command(self) -> None:
        runtime = await self.client.get("/auth/runtime")
        self.assertEqual(runtime.headers["X-Moegal-Instance"], self.control.instance)
        self.assertEqual(runtime.json(), {"mode": "local", "cloud_configured": False})
        for path in ("/desktop/stop", "/api/local/desktop/stop", "/auth/desktop/stop"):
            self.assertEqual((await self.client.post(path)).status_code, 404)
        self.assertEqual(await self.control.try_exit(), {"event": "stopping"})
        self.assertEqual((await self.client.post("/workspaces", json={"name": "late"})).status_code, 503)

    async def test_active_upload_can_finish_after_exit_cancel(self) -> None:
        started, resume = asyncio.Event(), asyncio.Event()

        async def content() -> AsyncIterator[bytes]:
            yield b"mes"
            started.set()
            await resume.wait()
            yield b"h"

        upload = asyncio.create_task(self.client.post("/uploads/drafts?name=a.bin&size=4", content=content()))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            self.assertEqual(await self.control.try_exit(), {"event": "busy", "writes": 1, "jobs": 0, "replies": 0})
            self.assertFalse(self.control.stopping)
        finally:
            resume.set()
        self.assertEqual((await upload).status_code, 201)
        self.assertEqual(await self.control.try_exit(), {"event": "stopping"})

    async def test_replies_jobs_and_cancellations(self) -> None:
        worker = self.sessions._start_reply("test", asyncio.sleep(30), "local", None)
        try:
            self.assertEqual((await self.control.try_exit())["replies"], 1)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

        pool = self.sessions.jobs.pool
        await pool.execute(
            """INSERT INTO moegal_jobs(id, owner, session_id, turn_id, model, prompt, command,
               description, state, backend, kind, execution_environment)
               VALUES ('test','local','session','turn','m','','','','completed','native','windows.shell','windows')"""
        )
        for state in ("submitting", "queued", "starting", "running"):
            await pool.execute("UPDATE moegal_jobs SET state=$1", state)
            self.assertEqual((await self.control.try_exit())["jobs"], 1)
        await pool.execute("UPDATE moegal_jobs SET state='completed',cancel_requested=true")
        self.assertEqual((await self.control.try_exit())["jobs"], 1)
        await pool.execute("UPDATE moegal_jobs SET cancel_requested=false")
        self.assertEqual(await self.control.try_exit(), {"event": "stopping"})


class DesktopProcess(unittest.IsolatedAsyncioTestCase):
    async def launch(self, root: Path, port: int) -> asyncio.subprocess.Process:
        """通过桌面版实际使用的匿名管道启动本机服务。

        Args:
            root: 测试专用目录，包含中文和空格。
            port: 当前用例的回环端口。
        """
        config = root / "桌面 测试.toml"
        config.write_text(
            f'[runtime]\nmode="local"\n[server]\nport={port}\n'
            f'[database]\npath={json.dumps(str(root / "moegal.db"))}\n'
            f'[native]\nworkspace_root={json.dumps(str(root / "workspaces"))}\n',
            encoding="utf-8",
        )
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-X", "utf8", "-m", "moegal_factory", "--mode", "local", "--desktop",
            "--config", str(config), "--api-only", cwd=ROOT, env={**os.environ, "PYDANTIC_AI_NO_BANNER": "1"},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )

        async def cleanup() -> None:
            if process.returncode is None:
                process.stdin.close()
                await asyncio.wait_for(process.wait(), 20)

        self.addAsyncCleanup(cleanup)
        return process

    async def read_event(self, process: asyncio.subprocess.Process) -> dict[str, Any]:
        """读取指定子进程的控制消息，失败时仅输出隔离测试进程的日志。

        Args:
            process: 通过 launch 启动的本机进程。
        """
        line = await asyncio.wait_for(process.stdout.readline(), 30)
        if not line:
            self.fail((await process.stderr.read()).decode(errors="replace"))
        return json.loads(line)

    async def test_owned_handshake_release_and_parent_disconnect(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        tokens = set()
        for command in (b"try_exit\n", b"stop\n", None):
            process = await self.launch(Path(temp.name), port)
            ready = await self.read_event(process)
            self.assertEqual(ready["event"], "ready")
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
                response = await client.get("/auth/runtime")
                self.assertEqual(response.headers["X-Moegal-Instance"], ready["instance"])
                tokens.add(ready["instance"])
            if command:
                process.stdin.write(command)
                await process.stdin.drain()
                self.assertEqual(await self.read_event(process), {"event": "stopping"})
            process.stdin.close()
            self.assertEqual(await asyncio.wait_for(process.wait(), 15), 0)
        self.assertEqual(len(tokens), 3)

    async def test_port_conflict_does_not_open_database(self) -> None:
        with TemporaryDirectory() as temp, socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            process = await self.launch(Path(temp), listener.getsockname()[1])
            self.assertEqual(await self.read_event(process), {"event": "port_busy"})
            await asyncio.wait_for(process.wait(), 15)
            self.assertFalse((Path(temp) / "moegal.db").exists())
