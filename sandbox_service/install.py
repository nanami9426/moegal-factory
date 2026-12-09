"""Install the private coordinator on a prepared Linux Docker/XFS host."""
import os
import pwd
import subprocess
from pathlib import Path

from .config import DIRECTORY, EGRESS_NETWORK, STATE, Settings


def install(python):
    from deploy import unit_path
    config = Settings.load()
    account = pwd.getpwnam(config.account)
    STATE.mkdir(mode=0o700, exist_ok=True)
    path = DIRECTORY / "sandbox.toml"
    os.chown(path, 0, 0)
    path.chmod(0o600)
    # A Dockerfile-only build context keeps the checkout and credentials out of the builder.
    with (DIRECTORY / "Dockerfile").open("rb") as dockerfile:
        subprocess.run(["docker", "build", "--network=none", "--build-arg", f"FILE_UID={account.pw_uid}",
                        "--build-arg", f"FILE_GID={account.pw_gid}", "-t", config.image, "-"],
                       stdin=dockerfile, check=True)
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
