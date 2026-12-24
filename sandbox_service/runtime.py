"""OpenSandbox manages containers. Commands and logs travel over Docker exec."""
import asyncio
import codecs
import json
import os
import pwd
import re
import socket
import sqlite3
import signal
import subprocess
import sys
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from pathlib import Path
from secrets import token_urlsafe

import httpx
from opensandbox.adapters.factory import AdapterFactory
from opensandbox.config import ConnectionConfig
from opensandbox.models.sandboxes import Host, SandboxImageSpec, Volume

from .config import EGRESS_NETWORK, STATE, runtime_args
from .workspace import Workspace


def resolver_mount(config):
    """返回联网沙箱可选的 DNS 配置文件路径。

    Args:
        config: 当前节点加载的沙箱网络模式和 DNS 服务器设置。
    """
    if config.network_mode == EGRESS_NETWORK and config.dns_servers:
        return STATE / "sandbox-resolv.conf"
    return None


def output(*args):
    return subprocess.check_output(args, text=True, timeout=20).strip()


def quota_volume(root):
    if not root.is_mount() or output("findmnt", "-n", "-o", "FSTYPE", "-T", root) != "xfs":
        raise RuntimeError(f"Required XFS mount unavailable: {root}")
    if "Enforcement: ON" not in output("xfs_quota", "-x", "-c", "state -p", root):
        raise RuntimeError(f"Project quotas disabled: {root}")


class Runtime:
    def __init__(self, config, service):
        self.config = config
        self.service = service
        user = pwd.getpwnam(config.account)
        self.identity = f"{user.pw_uid}:{user.pw_gid}"
        self.uid, self.gid = user.pw_uid, user.pw_gid

    def check(self):
        if self.config.network_mode == EGRESS_NETWORK:
            network, = json.loads(output("docker", "network", "inspect", EGRESS_NETWORK))
            if (network["Driver"] != "bridge" or network["Internal"]
                    or network["Options"].get("com.docker.network.bridge.enable_icc") != "false"):
                raise RuntimeError(f"{EGRESS_NETWORK} requires a non-internal bridge with enable_icc=false")
        quota_volume(self.config.root)
        info = json.loads(output("docker", "info", "--format", "{{json .}}"))
        quota_volume(Path(info["DockerRootDir"]))
        image = output(
            "docker", "image", "inspect", "--format",
            '{{.Config.User}} {{index .Config.Labels "moegal.turn-files"}}', self.config.image,
        )
        if image != f"{self.identity} 1":
            raise RuntimeError("Sandbox image user or turn-files label is invalid. Run python3 deploy.py sandbox install.")
        args = info["Runtimes"].get("runsc", {}).get("runtimeArgs", [])
        if (info["Driver"] != "overlay2" or args != runtime_args(args)
                or self.uid == 0):
            raise RuntimeError("Docker storage, gVisor runtime or sandbox image user is misconfigured")

    def workspace(
        self,
        owner: str,
        project: str | None,
        session: str | None,
    ) -> Workspace | None:
        """优先使用项目，同项目下的会话共享目录。无两个 ID 的旧请求使用临时容器。

        Args:
            owner: 已验证的账号 UUID。
            project: 绑定的项目 UUID，普通聊天为空。
            session: 普通聊天的会话 UUID。
        """
        if project:
            return Workspace(self.config.root, owner, "project", project)
        if session:
            return Workspace(self.config.root, owner, "session", session)
        return None

    def quota(
        self,
        db: sqlite3.Connection,
        workspace: Workspace,
        *,
        create_session: bool = False,
    ) -> None:
        """为当前工作区准备目录并核实 XFS 限额。调用方须持有网关租约锁。

        Args:
            db: 卷上的配额编号数据库。
            workspace: 当前任务或网关选定的工作区。
            create_session: 允许命令按需创建尚不存在的普通聊天目录。
        """
        quota_volume(self.config.root)
        directory = workspace.directory
        if not re.fullmatch(r"[/A-Za-z0-9_.-]+", str(directory)):
            raise ValueError("Unsupported workspace root for XFS project setup")
        workspace.prepare(self.uid, self.gid, create_session=create_session)
        number = workspace.quota_number(db)
        def quota(command):
            answer = output("xfs_quota", "-x", "-c", command, self.config.root)
            return answer
        quota(f"limit -p bhard={self.config.project_mib}m ihard={self.config.project_inodes} {number}")
        # 项目原件与临时发布副本继续共用项目硬配额，普通聊天的上传容量仍由 Harness 独立管理。
        trees = [directory]
        if workspace.kind == "project":
            trees.append(workspace.uploads.parent)
        for tree in trees:
            attrs = output("xfs_io", "-r", "-c", "stat", tree)
            if f"fsxattr.projid = {number}\n" not in attrs:
                quota(f"project -s -p {tree} {number}")
            if f"fsxattr.projid = {number}\n" not in output("xfs_io", "-r", "-c", "stat", tree):
                raise RuntimeError("Project quota assignment failed")
        for option, hard in (("-b", self.config.project_mib * 1024), ("-i", self.config.project_inodes)):
            report = quota(f"quota -p -v -N {option} {number}").splitlines()
            if not any(len(fields := line.split()) >= 4 and fields[3] == str(hard) for line in report):
                raise RuntimeError("Project quota limits are unavailable")

    async def create(self, turn, directory, lifetime=300, uploads=None):
        mounts = [Volume(name="project", host=Host(path=str(directory)), mount_path="/workspace")] if directory else []
        if uploads:
            mountpoint = directory / "user_upload" if directory else None
            if mountpoint and (mountpoint.is_symlink() or (mountpoint.exists() and (not mountpoint.is_dir() or any(mountpoint.iterdir())))):
                raise RuntimeError("Upload mount point is occupied")
            mounts.append(Volume(name="uploads", host=Host(path=str(uploads)), mount_path="/workspace/user_upload", read_only=True))
        result = await self.service.create_sandbox(
            spec=SandboxImageSpec(image=self.config.image), entrypoint=["sleep", "infinity"],
            env={}, metadata={"moegal.turn": turn}, timeout=timedelta(seconds=lifetime),
            resource={
                "cpu": f"{self.config.cpu_millis}m",
                "memory": f"{self.config.memory_mib}Mi",
                "disk": f"{self.config.disk_mib}Mi",
            },
            network_policy=None, extensions={}, volumes=mounts,
        )
        return result.id

    def containers(self, turn):
        return output("docker", "ps", "-aq", "--no-trunc", "--filter", f"label=moegal.turn={turn}").split()

    def inspect(self, turn, sid, directory, uploads=None):
        ids = self.containers(turn)
        if len(ids) != 1:
            raise RuntimeError("Expected one OpenSandbox container")
        data, = json.loads(output("docker", "inspect", ids[0]))
        config, host = data["Config"], data["HostConfig"]
        log_config = host["LogConfig"]
        mounts = [(m["Source"], m["Destination"], m["RW"]) for m in data["Mounts"]]
        expected = [(str(directory), "/workspace", True)] if directory else []
        if resolver := resolver_mount(self.config):
            expected.append((str(resolver), "/etc/resolv.conf", False))
        if uploads:
            expected.append((str(uploads), "/workspace/user_upload", False))
        if (config["Labels"].get("opensandbox.io/id") != sid or config["User"] != self.identity
                or not data["State"]["Running"] or host["Privileged"] or host["Runtime"] != "runsc"
                or log_config["Type"] != "json-file" or log_config["Config"].get("max-size") != "1m"
                or log_config["Config"].get("max-file") != "2"
                or host["NetworkMode"] != self.config.network_mode
                or set(data["NetworkSettings"]["Networks"]) != {self.config.network_mode}
                or host["CapAdd"] or "ALL" not in host["CapDrop"]
                or not any("no-new-privileges" in o for o in host["SecurityOpt"])
                or host["NanoCpus"] != self.config.cpu_millis * 1_000_000
                or host["Memory"] != self.config.memory_mib * 1024**2
                or host["PidsLimit"] != 128
                or int(host["StorageOpt"]["size"]) != self.config.disk_mib * 1024**2
                or sorted(mounts) != sorted(expected)):
            raise RuntimeError("Sandbox failed runtime isolation checks")
        return ids[0]

    async def workspace_file(self, container: str, request: dict) -> dict:
        """使用固定的容器内程序读写工作区。轮次协调器负责限时和异常时回收容器。

        Args:
            container: 已核对身份、运行状态和挂载的容器 ID。
            request: 通过文件工具参数校验的 JSON 对象，包含节点确定的工作区类型。
        """
        payload = json.dumps(request, ensure_ascii=False, allow_nan=False).encode("utf-8")
        proc = await asyncio.create_subprocess_exec(
            "docker", "exec", "-i", "--user", self.identity, "--workdir", "/workspace", container,
            "python3", "-I", "-B", "-S", "/opt/moegal/turn_files.py",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        try:
            # 用户路径和文件内容只走标准输入，不出现在命令行或宿主机文件系统中。
            proc.stdin.write(payload)
            await proc.stdin.drain()
            proc.stdin.close()
            try:
                await proc.stdout.readexactly(8 * 1024 * 1024 + 1)
            except asyncio.IncompleteReadError as exc:
                reply = exc.partial
            else:
                raise OverflowError("Workspace file response too large")
            if await proc.wait():
                raise RuntimeError("Workspace file worker failed")
            result = json.loads(reply)
            if not isinstance(result, dict):
                raise RuntimeError("Invalid workspace file response")
            return result
        finally:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
                # 超限或取消时管道可能仍有未读数据，排空后才能可靠等待客户端退出。
                with suppress(TimeoutError, OSError):
                    async with asyncio.timeout(3):
                        while await proc.stdout.read(65536):
                            pass
                        await proc.wait()

    async def read_image(self, container: str, path: str) -> bytes:
        """在已经鉴验的容器内以非 root 用户读取有界的普通文件。

        Args:
            container: 当前轮次通过 inspect 核对过的容器。
            path: /workspace 内的相对路径。
        """
        limit = 32 * 1024 * 1024
        # 路径作为参数传递；不拼入 shell，也不从宿主机跟随容器内的链接。
        reader = """
import os, stat, sys
path = sys.argv[1]
parts = path.split('/')
if not parts or any(p in ('', '.', '..') for p in parts) or parts[0].casefold() == 'user_upload':
    sys.exit(2)
fd = os.open('/workspace', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
try:
    for part in parts[:-1]:
        child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        os.close(fd)
        fd = child
    with os.fdopen(os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), 'rb') as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            sys.exit(2)
        sys.stdout.buffer.write(f.read(32 * 1024 * 1024 + 1))
finally:
    os.close(fd)
"""
        proc = await asyncio.create_subprocess_exec(
            "docker", "exec", "--user", self.identity, "--workdir", "/workspace", container,
            "python3", "-I", "-c", reader, path, stdin=subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(20):
                try:
                    await proc.stdout.readexactly(limit + 1)
                except asyncio.IncompleteReadError as exc:
                    if await proc.wait():
                        raise FileNotFoundError(path) from None
                    return exc.partial
                raise OverflowError("Image too large")
        finally:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()

    async def execute(self, container, command, seconds, on_log=None):
        proc = await asyncio.create_subprocess_exec(
            "docker", "exec", "--user", self.identity, "--workdir", "/workspace", container,
            "/bin/bash", "-c", command, stdin=subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        async def capture(stream, name):
            data = bytearray()
            truncated = False
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            while chunk := await stream.read(8192):
                if on_log and (text := decoder.decode(chunk)):
                    on_log(name, text.replace("\x00", "\ufffd"))
                available = 8192 - len(data)
                data.extend(chunk[:available])
                truncated |= len(chunk) > available
            if on_log and (tail := decoder.decode(b"", final=True)):
                on_log(name, tail)
            return data.decode("utf-8", "replace").replace("\x00", "\ufffd"), truncated
        try:
            async with asyncio.timeout(seconds):
                stdout, stderr, code = await asyncio.gather(capture(proc.stdout, "stdout"), capture(proc.stderr, "stderr"), proc.wait())
            return dict(status="completed", stdout=stdout[0], stderr=stderr[0], exit_code=code,
                        truncated=stdout[1] or stderr[1])
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass

                async def drain(stream):
                    while await stream.read(65536):
                        pass
                await asyncio.gather(drain(proc.stdout), drain(proc.stderr), return_exceptions=True)
                await proc.wait()


@asynccontextmanager
async def control(config):
    STATE.mkdir(mode=0o700, exist_ok=True)
    token = token_urlsafe(36)
    path = STATE / "opensandbox.toml"
    binds = []
    if resolver := resolver_mount(config):
        # gVisor 内的 Docker 回环 DNS 可能不可达，直接使用节点指定的上游解析器。
        resolver.write_text("".join(f"nameserver {server}\n" for server in config.dns_servers), encoding="ascii")
        resolver.chmod(0o644)
        binds.append(f"{resolver}:/etc/resolv.conf:ro")
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", config.control_port))
    path.write_text(f'''[server]
host = "127.0.0.1"
port = {config.control_port}
api_key = "{token}"
[runtime]
type = "docker"
execd_image = "opensandbox/execd:v1.1.0"
[docker]
network_mode = {json.dumps(config.network_mode)}
sandbox_binds = {json.dumps(binds)}
publish_host = "127.0.0.1"
host_ip = "127.0.0.1"
no_new_privileges = true
drop_capabilities = ["ALL"]
pids_limit = 128
[secure_runtime]
type = "gvisor"
docker_runtime = "runsc"
[storage]
allowed_host_paths = [{json.dumps(str(config.root))}]
''', encoding="utf-8")
    path.chmod(0o600)
    binary = Path(sys.executable).with_name("opensandbox-server")
    proc = await asyncio.create_subprocess_exec(binary, "--config", path, env={**os.environ, "HOME": str(STATE)})
    async def supervise():
        await proc.wait()
        os.kill(os.getpid(), signal.SIGTERM)

    watcher = asyncio.create_task(supervise())
    conn = ConnectionConfig(domain=f"127.0.0.1:{config.control_port}", api_key=token,
                            request_timeout=timedelta(seconds=45)).with_transport_if_missing()
    try:
        async with httpx.AsyncClient(trust_env=False) as http:
            for _ in range(150):
                if proc.returncode is not None:
                    raise RuntimeError("OpenSandbox control plane failed to start")
                try:
                    r = await http.get(f"http://127.0.0.1:{config.control_port}/health", timeout=1)
                    if r.is_success:
                        break
                except httpx.TransportError:
                    pass
                await asyncio.sleep(.2)
            else:
                raise RuntimeError("OpenSandbox startup timed out")
        runtime = Runtime(config, AdapterFactory(conn).create_sandbox_service())
        runtime.check()
        yield runtime
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        await conn.close_transport_if_owned()
        if proc.returncode is None:
            proc.terminate()
            await proc.wait()
