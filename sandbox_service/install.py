"""Install the private coordinator on a prepared Linux Docker/XFS host."""
import os
import pwd
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from .config import DIRECTORY, EGRESS_NETWORK, STATE, Settings


def build_image(image: str, uid: int, gid: int) -> None:
    """从显式列出的文件离线构建镜像，仓库和配置凭证不进入构建上下文。

    Args:
        image: 运行镜像名或临时验证标签。
        uid: 文件服务的非特权用户编号。
        gid: 文件服务的用户组编号。
    """
    common = DIRECTORY.parent / "filesystem_service"
    with TemporaryDirectory() as context:
        for source in (
            DIRECTORY / "Dockerfile", DIRECTORY / "turn_files.py",
            common / "disk.py", common / "disk_operations.py",
        ):
            shutil.copyfile(source, Path(context) / source.name)
        subprocess.run([
            "docker", "build", "--network=none", "--build-arg", f"FILE_UID={uid}",
            "--build-arg", f"FILE_GID={gid}", "-t", image, context,
        ], check=True)


def install(python: Path) -> None:
    from deploy import unit_path
    config = Settings.load()
    account = pwd.getpwnam(config.account)
    STATE.mkdir(mode=0o700, exist_ok=True)
    path = DIRECTORY / "sandbox.toml"
    os.chown(path, 0, 0)
    path.chmod(0o600)
    build_image(config.image, account.pw_uid, account.pw_gid)
    subprocess.run(["docker", "image", "inspect", "opensandbox/execd:v1.1.0"],
                   stdout=subprocess.DEVNULL, check=True)
    if config.network_mode == EGRESS_NETWORK:
        networks = subprocess.check_output(["docker", "network", "ls", "--format", "{{.Name}}"], text=True)
        if EGRESS_NETWORK not in networks.splitlines():
            subprocess.run(["docker", "network", "create", "--driver", "bridge",
                            "--opt", "com.docker.network.bridge.enable_icc=false", EGRESS_NETWORK], check=True)
    unit = Path("/etc/systemd/system/moegal-sandbox.service")
    unit.write_text(f"""[Unit]
Description=Moegal OpenSandbox coordinator
Requires=docker.service
After=docker.service
RequiresMountsFor={unit_path(config.root)}
ConditionPathIsMountPoint={unit_path(config.root)}

[Service]
WorkingDirectory={unit_path(DIRECTORY.parent)}
Environment="HOME={unit_path(STATE)}"
ExecStart="{unit_path(python)}" -m sandbox_service
Restart=always
RestartSec=3
UMask=0077
ProtectHome=true
NoNewPrivileges=true
KillMode=mixed
TimeoutStopSec=80

[Install]
WantedBy=multi-user.target
""")
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", unit.name], check=True)
    subprocess.run(["systemctl", "restart", unit.name], check=True)
