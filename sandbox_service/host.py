"""Provision a dedicated, bounded XFS volume or link the local Filesystem configuration."""
import argparse
import hashlib
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

from .config import Settings

VOLUMES = Path("/var/lib/moegal-sandbox")


def volume(name, target, size):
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
        with image.open("xb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            os.posix_fallocate(stream.fileno(), 0, size * 1024**3)
        subprocess.run(["mkfs.xfs", image], check=True)
    subprocess.run(["mount", "-o", "loop,prjquota", image, target], check=True)
    if mount not in fstab.read_text().splitlines():
        with fstab.open("a") as f:
            f.write("\n" + mount + "\n")
    subprocess.run(["systemctl", "daemon-reload"], check=True)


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
    actions.add_parser("link-filesystem")
    args = parser.parse_args()
    if args.action == "volume":
        volume(args.name, args.target, 6 if args.name == "docker" else 4)
    else:
        link_filesystem()
