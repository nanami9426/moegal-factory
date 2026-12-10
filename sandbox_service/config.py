import tomllib
from dataclasses import dataclass, field
from ipaddress import ip_address
from pathlib import Path

DIRECTORY = Path(__file__).resolve().parent
STATE = DIRECTORY / ".local"
EGRESS_NETWORK = "moegal-egress"

@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    control_port: int
    root: Path
    image: str
    account: str
    token: str = field(repr=False)
    background_slots: int = 10
    background_seconds: int = 3600
    network_mode: str = "none"
    dns_servers: tuple[str, ...] = ()
    foreground_slots: int = 2
    cpu_millis: int = 500
    memory_mib: int = 512
    disk_mib: int = 128
    project_mib: int = 256
    project_inodes: int = 16384

    @classmethod
    def load(cls) -> "Settings":
        """读取节点 TOML，校验路径、身份凭证和资源配置。"""
        with (DIRECTORY / "sandbox.toml").open("rb") as stream:
            data = tomllib.load(stream)
        server, sandbox = data["server"], data["sandbox"]
        if server["host"] != "127.0.0.1" or len(sandbox["token"]) < 32:
            raise ValueError("Sandbox requires a loopback listener and a generated service credential")
        root = Path(sandbox["workspace_root"])
        if not root.is_absolute() or root.resolve() != root or root == Path("/") or root.is_relative_to(DIRECTORY.parent):
            raise ValueError("workspace_root must be a dedicated absolute path outside the checkout")
        slots = sandbox.get("background_slots", 10)
        foreground_slots = sandbox.get("foreground_slots", 2)
        if type(foreground_slots) is not int or foreground_slots < 1:
            raise ValueError("sandbox.foreground_slots must be a positive integer")
        seconds = sandbox.get("background_seconds", 3600)
        if type(slots) is not int or type(seconds) is not int or min(slots, seconds) < 1:
            raise ValueError("Background slots and execution time must be positive integers")
        network_mode = sandbox.get("network_mode", "none")
        if network_mode not in ("none", EGRESS_NETWORK):
            raise ValueError(f"sandbox.network_mode must be 'none' or '{EGRESS_NETWORK}'")
        servers = sandbox.get("dns_servers", [])
        if not isinstance(servers, list) or len(servers) > 3 or not all(isinstance(s, str) for s in servers):
            raise ValueError("sandbox.dns_servers must list up to three DNS server addresses")
        dns_servers = tuple(str(ip_address(s)) for s in servers)
        resources = {}
        for key in ("cpu_millis", "memory_mib", "disk_mib", "project_mib", "project_inodes"):
            value = sandbox.get(key, getattr(cls, key))
            if type(value) is not int or value < 1:
                raise ValueError(f"sandbox.{key} must be a positive integer")
            resources[key] = value
        return cls(
            host=server["host"],
            port=server["port"],
            control_port=sandbox["control_port"],
            root=root,
            image=sandbox["image"],
            account=sandbox["filesystem_account"],
            token=sandbox["token"],
            background_slots=slots,
            background_seconds=seconds,
            network_mode=network_mode,
            dns_servers=dns_servers,
            foreground_slots=foreground_slots,
            **resources,
        )
