"""以当前 Windows 账号执行 PowerShell。作业对象仅用于回收进程树，不提供沙箱隔离。"""

import asyncio
import codecs
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

import anyio
from anyio.abc import ByteReceiveStream, Process

_LIMIT = 8192
_ENVIRONMENT = {
    "APPDATA", "COMPUTERNAME", "COMSPEC", "CONDA_DEFAULT_ENV", "CONDA_PREFIX", "CUDA_DEVICE_ORDER",
    "CUDA_HOME", "CUDA_PATH", "CUDA_VISIBLE_DEVICES", "CUDNN_PATH", "HOME", "HOMEDRIVE", "HOMEPATH",
    "LOCALAPPDATA", "NUMBER_OF_PROCESSORS", "NVIDIA_VISIBLE_DEVICES", "OS", "PATH", "PATHEXT",
    "PROCESSOR_ARCHITECTURE", "VIRTUAL_ENV", "VULKAN_SDK",
    "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "PSMODULEPATH",
    "SYSTEMDRIVE", "SYSTEMROOT", "TEMP", "TMP", "USERNAME", "USERPROFILE", "WINDIR",
}

# 参数固定。命令作为 UTF-8 字节单独写入，避免 Windows 参数转义、长度限制及命令行泄漏。
_BOOTSTRAP = """
$ErrorActionPreference = 'Stop'
$utf8 = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = $utf8
[Console]::InputEncoding = $OutputEncoding = $utf8
if ($PSStyle) { $PSStyle.OutputRendering = 'PlainText' }
# Windows PowerShell 5.1 启动时会把目录名中的方括号当作通配符。
Set-Location -LiteralPath ([Environment]::CurrentDirectory)
& ([scriptblock]::Create([Console]::In.ReadToEnd()))
if ($LASTEXITCODE) { exit $LASTEXITCODE }
"""


def get_shell_path() -> str | None:
    """只在 Windows 查找 PowerShell，优先使用新版 pwsh。"""
    if sys.platform != "win32":
        return None
    return shutil.which("pwsh.exe") or shutil.which("powershell.exe")


@contextmanager
def _process_tree(process: Process) -> Iterator[None]:
    """用 Windows 作业对象兜住本次命令，父进程退出或取消时回收整个进程树。

    Args:
        process: 已启动且等待从标准输入读取命令的 PowerShell 进程。
    """
    # Linux 部署不安装 pywin32。作业对象绑定前不给子进程发送任何用户命令。
    import win32api
    import win32con
    import win32job

    job = win32job.CreateJobObject(None, "")
    try:
        info = win32job.JobObjectExtendedLimitInformation
        limits = win32job.QueryInformationJobObject(job, info)
        limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, info, limits)
        handle = win32api.OpenProcess(
            win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, process.pid,
        )
        try:
            win32job.AssignProcessToJobObject(job, handle)
        finally:
            handle.Close()
        yield
    finally:
        job.Close()


async def run_powershell(
    command: str,
    cwd: Path,
    *,
    timeout: float,
    on_output: Callable[[str, str], None] | None = None,
) -> dict:
    """执行一条本机命令，分别保留 stdout 和 stderr 的前 8192 字节。

    Args:
        command: 已获准在本机执行的 PowerShell 命令文本。
        cwd: 本次命令的 Windows 工作目录。
        timeout: 最长运行秒数，包含 PowerShell 启动时间。
        on_output: 实时日志回调，接收流名及未截断的文本块。

    Returns:
        含 status、exit_code、stdout、stderr、truncated 的命令结果。
        外部取消会回收进程并继续向上抛出 CancelledError。
    """
    output = {"stdout": bytearray(), "stderr": bytearray()}
    truncated = False
    exit_code = None
    status = "failed"
    error = ""

    async def capture(stream: ByteReceiveStream, name: str) -> None:
        nonlocal truncated
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        while True:
            try:
                chunk = await stream.receive(_LIMIT)
            except anyio.EndOfStream:
                break
            if on_output and (text := decoder.decode(chunk)):
                on_output(name, text.replace("\x00", "\ufffd"))
            remaining = _LIMIT - len(output[name])
            output[name].extend(chunk[:remaining])
            truncated |= len(chunk) > remaining
        if on_output and (tail := decoder.decode(b"", final=True)):
            on_output(name, tail)

    shell = get_shell_path()
    if not shell:
        error = "本机 Windows PowerShell 不可用。"
    elif not command.strip() or "\x00" in command:
        error = "请提供有效的 PowerShell 命令。"
    else:
        import pywintypes

        env = {k: v for k, v in os.environ.items() if k.upper() in _ENVIRONMENT}
        env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        try:
            async with asyncio.timeout(timeout):
                async with await anyio.open_process(
                    [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _BOOTSTRAP],
                    cwd=cwd,
                    env=env,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                ) as process:
                    assert process.stdin and process.stdout and process.stderr
                    readers = [
                        asyncio.create_task(capture(process.stdout, "stdout")),
                        asyncio.create_task(capture(process.stderr, "stderr")),
                    ]
                    try:
                        with _process_tree(process):
                            await process.stdin.send(command.encode())
                            await process.stdin.aclose()
                            exit_code = await process.wait()
                    finally:
                        # 绑定作业对象失败时也不能遗留一个等待标准输入的进程。
                        if process.returncode is None:
                            with suppress(ProcessLookupError):
                                process.kill()
                        await asyncio.gather(*readers)
            status = "completed" if exit_code == 0 else "failed"
        except TimeoutError:
            exit_code = None
            status, error = "timed_out", "本机 PowerShell 命令执行超时。"
        except (OSError, pywintypes.error, anyio.BrokenResourceError):
            error = "本机 PowerShell 启动或执行失败。"
    return {
        "status": status,
        "exit_code": exit_code,
        "stdout": output["stdout"].decode("utf-8", "replace").replace("\x00", "\ufffd"),
        "stderr": output["stderr"].decode("utf-8", "replace").replace("\x00", "\ufffd") or error,
        "truncated": truncated,
    }
