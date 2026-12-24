import asyncio
import logging
import socket
import subprocess
from contextlib import asynccontextmanager, suppress
from urllib.parse import urlsplit

from .config import ROOT, Settings

log = logging.getLogger(__name__)


def forwarding(settings: Settings) -> list[tuple[int, int]]:
    db = urlsplit(settings.database.dsn.get_secret_value())
    if db.hostname != "127.0.0.1" or not db.port:
        raise ValueError("启用 SSH 时，DSN 需要显式指定 127.0.0.1 和本地端口")
    ports = [(db.port, settings.ssh.database_port)]
    if settings.filesystem.enabled:
        fs = urlsplit(settings.filesystem.url)
        if fs.hostname != "127.0.0.1" or not fs.port or fs.port == db.port:
            raise ValueError("SSH Filesystem URL 需要独立的本机回环端口")
        ports.append((fs.port, settings.ssh.filesystem_port))
    if settings.sandbox.enabled:
        sb = urlsplit(settings.sandbox.url)
        if sb.hostname != "127.0.0.1" or not sb.port or any(sb.port == local for local, _ in ports):
            raise ValueError("SSH Sandbox URL 需要独立的本机回环端口")
        ports.append((sb.port, settings.ssh.sandbox_port))
    return ports


def listening(port):
    with socket.socket() as sock:
        sock.settimeout(.2)
        return sock.connect_ex(("127.0.0.1", port)) == 0


@asynccontextmanager
async def open_tunnel(settings: Settings):
    ssh = settings.ssh
    if not ssh.host or ssh.host.startswith("-") or not ssh.user:
        raise ValueError("请在 harness.toml 配置 ssh.host 与 ssh.user")
    directory = ROOT / ".local" / "ssh"
    key, hosts = directory / "id_ed25519", directory / "known_hosts"
    if not key.is_file() or not hosts.is_file():
        raise ValueError(f"请按 README 在 {directory} 配置 SSH 私钥和已核验的 known_hosts")
    ports = forwarding(settings)
    command = ["ssh", "-F", "none", "-NT", "-i", str(key), "-p", str(ssh.port),
               "-l", ssh.user, "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
               "-o", "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no",
               "-o", f'UserKnownHostsFile="{hosts.as_posix()}"',
               "-o", "ExitOnForwardFailure=yes", "-o", "ConnectTimeout=5",
               "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=2"]
    for local, remote in ports:
        if listening(local):
            raise RuntimeError(f"SSH 转发端口 {local} 已被占用")
        command.extend(["-L", f"127.0.0.1:{local}:127.0.0.1:{remote}"])
    command.append(ssh.host)
    ready = asyncio.Event()

    async def supervise():
        while True:
            proc = subprocess.Popen(command, stdin=subprocess.DEVNULL)
            try:
                while proc.poll() is None:
                    if not ready.is_set() and all(listening(port) for port, _ in ports):
                        ready.set()
                    await asyncio.sleep(.2 if not ready.is_set() else 1)
                if not ready.is_set():
                    raise RuntimeError("SSH 隧道启动失败，请检查主机指纹、公钥授权及端口")
                log.warning("SSH 隧道已退出，3 秒后重连")
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        await asyncio.to_thread(proc.wait, 3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        await asyncio.to_thread(proc.wait)
            await asyncio.sleep(3)

    task = asyncio.create_task(supervise())
    waiter = asyncio.create_task(ready.wait())
    try:
        done, _ = await asyncio.wait([waiter, task], timeout=15, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            await task
        if waiter not in done:
            raise RuntimeError("等待 SSH 转发端口超时")
        yield
    finally:
        waiter.cancel()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await waiter
        with suppress(asyncio.CancelledError):
            await task
