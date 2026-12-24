"""Provision a dedicated, bounded XFS volume or link the local Filesystem configuration."""
import argparse
import hashlib
import json
import os
import platform
import shutil
import tempfile
import urllib.request
import re
import subprocess
import tomllib
from pathlib import Path

from .config import GVISOR_PLATFORMS, Settings, runtime_args

VOLUMES = Path("/var/lib/moegal-sandbox")


def volume(name: str, target: Path, size: int) -> None:
    """创建并挂载专用 XFS 卷，不覆盖已有数据或调整已有卷大小。

    Args:
        name: 卷名称（docker 或 projects）。
        target: 专用的绝对挂载路径。
        size: 新建卷容量，单位 GiB。
    """
    if name not in ("docker", "projects") or type(size) is not int or size < 1:
        raise ValueError("Provide a valid volume name and positive size in GiB")
    if not target.is_absolute() or not re.fullmatch(r"[/A-Za-z0-9_.-]+", str(target)) or target.resolve() != target:
        raise ValueError("Provide a dedicated absolute mount path")
    if target == Path("/") or (name == "docker" and target != Path("/var/lib/docker")):
        raise ValueError("Invalid volume target")
    target.mkdir(mode=0o700, exist_ok=True, parents=True)
    image = VOLUMES / (name + ".xfs")
    mount = f"{image} {target} xfs loop,prjquota,nofail 0 0"
    fstab = Path("/etc/fstab")
    if target.is_mount():
        if mount not in fstab.read_text().splitlines():
            raise ValueError("Mount already in use. Check its XFS project quotas before proceeding")
        return
    if any(target.iterdir()):
        raise ValueError("Mount target contains data. Follow the migration procedure in README")
    VOLUMES.mkdir(mode=0o700, exist_ok=True)
    if not image.exists():
        with tempfile.NamedTemporaryFile(dir=VOLUMES) as stream:
            os.posix_fallocate(stream.fileno(), 0, size * 1024**3)
            subprocess.run(["mkfs.xfs", stream.name], check=True)
            os.link(stream.name, image)
    if subprocess.check_output(["losetup", "-j", image]).strip():
        raise ValueError("The volume is already attached to another loop device")
    subprocess.run(["mount", "-o", "loop,prjquota", image, target], check=True)
    if mount not in fstab.read_text().splitlines():
        with fstab.open("a") as f:
            f.write("\n" + mount + "\n")
    subprocess.run(["systemctl", "daemon-reload"], check=True)


def install_gvisor():
    if Path("/usr/local/bin/runsc").exists():
        return
    arch = platform.machine()
    if arch not in {"x86_64", "aarch64"}:
        raise ValueError("Unsupported gVisor architecture")
    release = "https://storage.googleapis.com/gvisor/releases/release/20261130.0/" + arch
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / "gvisor.tar.bz2"
        with urllib.request.urlopen(release + "/" + archive.name, timeout=90) as src, archive.open("wb") as dest:
            shutil.copyfileobj(src, dest)
        with urllib.request.urlopen(release + "/" + archive.name + ".sha512", timeout=20) as src:
            expected = src.read(1024).decode().split()[0]
        with archive.open("rb") as src:
            if hashlib.file_digest(src, "sha512").hexdigest() != expected:
                raise ValueError("gVisor release checksum mismatch")
        subprocess.run(["tar", "-xjf", archive, "--no-same-owner", "-C", "/usr/local/bin"], check=True)


def configure_runtime(gvisor_platform: str | None = None) -> None:
    """在专用节点安装或更新 gVisor 配置，变更前检查运行中的容器。

    Args:
        gvisor_platform: 管理员选择的 gVisor 平台，默认保留节点已有设置。
    """
    data = Path("/var/lib/docker")
    if not data.is_mount():
        raise ValueError("First prepare Docker's dedicated XFS volume")
    install_gvisor()
    daemon = Path("/etc/docker/daemon.json")
    config = json.loads(daemon.read_text()) if daemon.exists() else {}
    before = json.dumps(config, sort_keys=True)
    if config.get("storage-driver", "overlay2") != "overlay2" or config.get("data-root", str(data)) != str(data):
        raise ValueError("Existing Docker storage configuration points to a different driver or volume")
    runtimes = config.setdefault("runtimes", {})
    profile = runtimes.setdefault("runsc", {"path": "/usr/local/bin/runsc"})
    if profile.get("path") != "/usr/local/bin/runsc":
        raise ValueError("Existing runsc profile uses a different runtime binary")
    args = runtime_args(profile.get("runtimeArgs", []), gvisor_platform)
    if "--platform=kvm" in args and not Path("/dev/kvm").is_char_device():
        raise ValueError("The gVisor KVM platform requires /dev/kvm")
    profile["runtimeArgs"] = args
    features = config.setdefault("features", {})
    if features.get("containerd-snapshotter") is True:
        raise ValueError("A dedicated Docker node using the classic image store is required")
    features["containerd-snapshotter"] = False
    config["storage-driver"] = "overlay2"
    config["log-driver"] = "json-file"
    config.setdefault("log-opts", {}).update({"max-size": "1m", "max-file": "2"})
    changed = before != json.dumps(config, sort_keys=True)
    running = subprocess.run(["systemctl", "is-active", "--quiet", "docker"]).returncode == 0
    if running and changed and subprocess.check_output(["docker", "ps", "-q"]).strip():
        raise ValueError("Drain active containers before changing the Docker runtime")
    if changed:
        daemon.parent.mkdir(exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=daemon.parent, delete=False) as tmp:
            json.dump(config, tmp, indent=2)
            tmp.write("\n")
        pending = Path(tmp.name)
        try:
            subprocess.run(["dockerd", "--validate", "--config-file", pending], check=True)
            pending.replace(daemon)
        finally:
            pending.unlink(missing_ok=True)
    dropin = Path("/etc/systemd/system/docker.service.d/moegal-storage.conf")
    dropin.parent.mkdir(parents=True, exist_ok=True)
    dropin.write_text("[Unit]\nRequiresMountsFor=/var/lib/docker\nConditionPathIsMountPoint=/var/lib/docker\n")
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", "docker"], check=True)
    subprocess.run(["systemctl", "restart" if changed and running else "start", "docker"], check=True)


def link_filesystem():
    from filesystem_service.config import CONFIG
    s = Settings.load()
    original = CONFIG.read_text("utf-8")
    config = tomllib.loads(original)
    if Path(config["filesystem"]["workspace_root"]).resolve() != s.root:
        raise ValueError("Filesystem and Sandbox must refer to the same mounted volume")
    token = hashlib.sha256(("quota/" + s.token).encode()).hexdigest()
    values = {"url": f"http://127.0.0.1:{s.port}", "token": token}
    if config.get("sandbox") == values:
        return
    if "sandbox" in config:
        raise ValueError("Remove or update the existing [sandbox] block before linking")
    with CONFIG.open("a", encoding="utf-8") as stream:
        stream.write("\n[sandbox]\n" + "".join(f"{k} = {json.dumps(v)}\n" for k, v in values.items()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    create = actions.add_parser("volume")
    create.add_argument("name", choices=("docker", "projects"))
    create.add_argument("target", type=Path)
    create.add_argument("--size-gib", type=int, help="New volume size in GiB (default: docker 6, projects 4)")
    runtime = actions.add_parser("runtime")
    runtime.add_argument("--platform", choices=GVISOR_PLATFORMS, help="Select the gVisor platform")
    actions.add_parser("link-filesystem")
    args = parser.parse_args()
    if args.action == "volume":
        size = args.size_gib if args.size_gib is not None else (6 if args.name == "docker" else 4)
        volume(args.name, args.target, size)
    elif args.action == "runtime":
        configure_runtime(args.platform)
    else:
        link_filesystem()
