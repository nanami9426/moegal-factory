"""通过真实 Windows PowerShell 进程验证命令、环境和生命周期。"""

import asyncio
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from native_worker.powershell import get_shell_path, run_powershell


@unittest.skipUnless(get_shell_path(), "只在安装 PowerShell 的 Windows 上验证本机命令")
class WindowsRunnerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.cwd = Path(self.enterContext(tempfile.TemporaryDirectory())) / "中文 [目录] '"
        self.cwd.mkdir()

    async def test_shell_and_child_tools_use_local_environment_without_service_secrets(self) -> None:
        tools = Path(sys.executable).parent
        environment = {
            "MOEGAL_TEST_SECRET": "not-for-shell",
            "CUDA_VISIBLE_DEVICES": "0,2",
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
        }
        script = """
if ($env:MOEGAL_TEST_SECRET) { throw '服务凭据泄漏' }
Write-Output $env:CUDA_VISIBLE_DEVICES
Write-Output '中文 "引号" 和 $变量'
python.exe -c "import os,sys; print(os.getcwd()); print('子进程错误',file=sys.stderr)"
"""
        for shell in {"pwsh.exe", "powershell.exe"}:
            path = shutil.which(shell)
            if not path:
                continue
            with self.subTest(shell=shell), patch.dict(os.environ, environment), patch(
                "native_worker.powershell.get_shell_path", return_value=path,
            ):
                result = await run_powershell(script, self.cwd, timeout=15)
                self.assertEqual(result["status"], "completed", result)
                self.assertEqual(result["exit_code"], 0)
                self.assertEqual(result["stdout"].splitlines(), [
                    "0,2", '中文 "引号" 和 $变量', str(self.cwd),
                ])
                self.assertEqual(result["stderr"].strip(), "子进程错误")
                self.assertFalse(result["truncated"])
        if shutil.which("git.exe"):
            result = await run_powershell("git.exe --version", self.cwd, timeout=15)
            self.assertIn("git version", result["stdout"])

    async def test_exit_code_and_powershell_errors(self) -> None:
        result = await run_powershell("cmd.exe /D /C exit 17", self.cwd, timeout=15)
        self.assertEqual((result["status"], result["exit_code"]), ("failed", 17))
        result = await run_powershell("Get-Item -LiteralPath '不存在'", self.cwd, timeout=15)
        self.assertEqual(result["status"], "failed")
        self.assertNotEqual(result["exit_code"], 0)
        self.assertIn("不存在", result["stderr"])

    async def test_summary_is_bounded_but_streaming_output_is_complete(self) -> None:
        logs: dict[str, list[str]] = {"stdout": [], "stderr": []}
        result = await run_powershell(
            "[Console]::Out.Write('a' * 15000); [Console]::Error.Write('错误' * 8000)",
            self.cwd, timeout=15, on_output=lambda name, text: logs[name].append(text),
        )
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["truncated"])
        self.assertEqual(result["stdout"], "a" * 8192)
        self.assertEqual("".join(logs["stdout"]), "a" * 15000)
        self.assertEqual("".join(logs["stderr"]), "错误" * 8000)

    async def test_timeout(self) -> None:
        result = await run_powershell("Start-Sleep -Seconds 30", self.cwd, timeout=1)
        self.assertEqual((result["status"], result["exit_code"]), ("timed_out", None))

    async def test_cancel_kills_parent_and_child(self) -> None:
        import win32api
        import win32con
        import win32event

        received = asyncio.Event()
        stdout = ""

        def capture(name: str, text: str) -> None:
            nonlocal stdout
            if name == "stdout":
                stdout += text
                if "\n" in stdout:
                    received.set()

        # 在确认两个进程均存活后取消，再用同一批句柄验证它们确实退出。
        executable = sys.executable.replace("'", "''")
        # Windows PowerShell 5.1 的 Start-Process 会把工作目录里的方括号当作通配符。
        command = f"""
$dir = $PWD.Path
if ($PSVersionTable.PSVersion.Major -eq 5) {{ $dir = [System.Management.Automation.WildcardPattern]::Escape($dir) }}
$child = Start-Process -WindowStyle Hidden -PassThru -WorkingDirectory $dir -FilePath '{executable}' `
    -ArgumentList '-I -c "import time; time.sleep(30)"'
[Console]::WriteLine("$PID $($child.Id)")
Start-Sleep -Seconds 30
"""
        task = asyncio.create_task(run_powershell(command, self.cwd, timeout=30, on_output=capture))
        handles = []
        try:
            await asyncio.wait_for(received.wait(), timeout=10)
            for pid in stdout.strip().split():
                handle = win32api.OpenProcess(win32con.SYNCHRONIZE, False, int(pid))
                handles.append(handle)
                self.assertEqual(win32event.WaitForSingleObject(handle, 0), win32event.WAIT_TIMEOUT)
            self.assertEqual(len(handles), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            for handle in handles:
                code = await asyncio.to_thread(win32event.WaitForSingleObject, handle, 3000)
                self.assertEqual(code, win32event.WAIT_OBJECT_0)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            for handle in handles:
                handle.Close()
