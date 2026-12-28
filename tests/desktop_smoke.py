"""可选的 Windows 桌面集成验证。先编译 Release 版，再运行 python -m tests.desktop_smoke。"""

import asyncio
import json
import os
import socket
import sqlite3
import sys
import tempfile
import unittest
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from subprocess import Popen
from uuid import uuid4

import httpx
from fastapi import FastAPI, Request, Response

from frontend.tests.dual_backend import serve
from moegal_factory.profiles import ROOT

if sys.platform == "win32":
    import win32con
    import win32gui
    import win32process


def offline_model() -> FastAPI:
    """只在回环接口模拟发起一次固定的 PowerShell 任务，不转发请求或执行模型输入。"""
    app = FastAPI()

    @app.get("/v1/models")
    async def models() -> dict:
        return {"object": "list", "data": [{"id": "demo", "created": 1, "object": "model", "owned_by": "test"}]}

    @app.post("/v1/chat/completions")
    async def reply(request: Request) -> Response:
        body = await request.json()
        base = {"id": "test", "created": 1, "model": "demo"}
        if not body.get("stream"):
            choice = {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "测试任务"}}
            return Response(json.dumps({**base, "object": "chat.completion", "choices": [choice]}),
                            media_type="application/json")
        # 固定命令只在临时工作区写入校验文件。后续工具回执及自动续答都返回普通正文。
        delta = {"content": "任务状态已更新。"}
        reason = "stop"
        if not any(message["role"] in ("tool", "assistant") for message in body["messages"]):
            args = {
                "command": "Start-Sleep -Seconds 8; Set-Content -LiteralPath desktop-ok.txt -Value verified -Encoding ascii",
                "description": "桌面托盘验证",
            }
            delta = {"tool_calls": [{
                "index": 0, "id": "desktop", "type": "function",
                "function": {"name": "submit_command", "arguments": json.dumps(args)},
            }]}
            reason = "tool_calls"
        chunk = {**base, "object": "chat.completion.chunk",
                 "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
        return Response(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n", media_type="text/event-stream")

    return app


def windows(pid: int, name: str) -> list[int]:
    """只查找此次测试程序自己的窗口，不操作桌面上的其他应用。

    Args:
        pid: 本次启动的桌面进程号。
        name: 原生窗口类名。
    """
    result: list[int] = []

    def collect(hwnd: int, _: object) -> None:
        if win32process.GetWindowThreadProcessId(hwnd)[1] == pid and win32gui.GetClassName(hwnd) == name:
            result.append(hwnd)

    win32gui.EnumWindows(collect, None)
    return result


async def until(condition: Callable[[], bool], seconds: int = 15) -> None:
    """等待目标窗口状态或测试产物出现。

    Args:
        condition: 检查目标条件的无参函数。
        seconds: 最大等待秒数。
    """
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(.1)


async def tray_exit(pid: int) -> None:
    """在当前测试的真实托盘菜单中触发退出，不移动鼠标或模拟全局按键。

    Args:
        pid: 测试桌面进程号。
    """
    tray, = windows(pid, "tray_icon_app")
    # 对应 Cargo.lock 中 tray-icon 的 WM_USER_TRAYICON 和 Win32 的 MN_GETHMENU。
    # 切换焦点可能使刚出现的托盘菜单自动收起，只有看不到菜单时才重新请求。
    async with asyncio.timeout(5):
        while not windows(pid, "#32768"):
            win32gui.PostMessage(tray, 6002, 0, win32con.WM_RBUTTONUP)
            await asyncio.sleep(.25)
    popup, = windows(pid, "#32768")
    menu = win32gui.SendMessage(popup, 0x01E1, 0, 0)
    try:
        last = win32gui.GetMenuItemCount(menu) - 1
        item = win32gui.GetMenuItemID(menu, last)
    finally:
        win32gui.SendMessage(tray, win32con.WM_CANCELMODE, 0, 0)
    win32gui.PostMessage(tray, win32con.WM_COMMAND, item, 0)


@unittest.skipUnless(sys.platform == "win32", "需要 Windows 图形会话")
class WindowsSmoke(unittest.IsolatedAsyncioTestCase):
    async def test_real_tray_and_native_job(self) -> None:
        """验证关窗、单实例、真实命令、退出拦截和 SQLite 释放。"""
        binary = ROOT / "frontend/src-tauri/target/release/moegal-desktop.exe"
        self.assertTrue(binary.is_file(), "请先运行 python deploy.py desktop start 并退出。")
        self.assertFalse(win32gui.FindWindow("com.moegalfactory.desktop-sic", None), "请先退出已打开的鸽酱。")
        with tempfile.TemporaryDirectory(prefix="moegal desktop ", ignore_cleanup_errors=True) as folder:
            root = Path(folder)
            config = root / "本机.toml"
            db = root / "local.db"
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            async with serve(offline_model()) as model:
                config.write_text(
                    f'[runtime]\nmode="local"\n[server]\nport={port}\n'
                    f'[database]\npath={json.dumps(str(db))}\n'
                    f'[native]\nworkspace_root={json.dumps(str(root / "work"))}\n'
                    f'[model]\ndefault_model="Mock::demo"\n[model.Mock]\nbase_url="{model}/v1"\napi_key="offline"\n',
                    encoding="utf-8",
                )
                env = {**os.environ, "NO_PROXY": "127.0.0.1", "WEBVIEW2_USER_DATA_FOLDER": str(root / "view")}
                command: list[Path | str] = [binary, "--config", config]
                with Popen(command, env=env) as host:
                    try:
                        await self.check_host(host, command, env, port, root)
                    finally:
                        if host.poll() is None:
                            host.terminate()
                            host.wait(10)
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
                self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            with socket.socket() as sock:
                sock.settimeout(.5)
                self.assertNotEqual(await asyncio.to_thread(sock.connect_ex, ("127.0.0.1", port)), 0)

    async def check_host(
        self,
        host: Popen,
        command: list[Path | str],
        env: dict[str, str],
        port: int,
        root: Path,
    ) -> None:
        """仅用本机 HTTP 和当前进程窗口验证桌面宿主的生命周期。

        Args:
            host: 已启动的独立桌面程序。
            command: 重复启动时使用相同命令验证单实例。
            env: 本次测试专用的 WebView2 环境。
            port: 独立本机服务的监听端口。
            root: 测试项目临时目录。
        """
        def window(title: str) -> int:
            return next((hwnd for hwnd in windows(host.pid, "Tauri Window")
                         if win32gui.GetWindowText(hwnd) == title and win32gui.IsWindowVisible(hwnd)), 0)

        await until(lambda: bool(window("鸽酱")), 45)
        main = window("鸽酱")
        origin = f"http://127.0.0.1:{port}"
        async with httpx.AsyncClient(base_url=origin, trust_env=False, headers={"Origin": origin}) as api:
            (await api.post("/auth/local-session", headers={"X-Moegal-Local": "1"})).raise_for_status()
            instance = (await api.get("/auth/runtime")).headers["X-Moegal-Instance"]
            session = uuid4()
            (await api.put(f"/sessions/{session}/turns/{uuid4()}", json={
                "create_session": True, "message": "桌面验证",
            })).raise_for_status()
            async with asyncio.timeout(20):
                while not (tasks := (await api.get("/tasks")).raise_for_status().json()):
                    await asyncio.sleep(.1)
                self.assertIn(tasks[0]["state"], {"submitting", "queued", "starting", "running"})
            win32gui.PostMessage(main, win32con.WM_CLOSE, 0, 0)
            await until(lambda: not window("鸽酱"))
            await tray_exit(host.pid)
            await until(lambda: bool(window("鸽酱 · 本机服务")), 5)
            win32gui.PostMessage(window("鸽酱 · 本机服务"), win32con.WM_CLOSE, 0, 0)
            await until(lambda: not window("鸽酱 · 本机服务"))
            await until(lambda: any((root / "work").rglob("desktop-ok.txt")), 25)
            self.assertFalse(window("鸽酱"))
            with Popen(command, env=env) as second:
                self.assertEqual(await asyncio.to_thread(second.wait, 10), 0)
            await until(lambda: window("鸽酱") == main)
            self.assertEqual((await api.get("/auth/runtime")).headers["X-Moegal-Instance"], instance)
            async with asyncio.timeout(20):
                while True:
                    turns = (await api.get(f"/sessions/{session}")).raise_for_status().json()["turns"]
                    if len(turns) == 2 and turns[1]["status"] == "completed":
                        break
                    await asyncio.sleep(.25)
            self.assertEqual((await api.get("/tasks")).json()[0]["state"], "completed")
        await tray_exit(host.pid)
        self.assertEqual(await asyncio.to_thread(host.wait, 20), 0)


if __name__ == "__main__":
    unittest.main()
