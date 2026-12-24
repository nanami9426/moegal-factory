import tomllib
from dataclasses import dataclass, field
from ipaddress import ip_address
from pathlib import Path

DIRECTORY = Path(__file__).resolve().parent
STATE = DIRECTORY / ".local"
EGRESS_NETWORK = "moegal-egress"
GVISOR_PLATFORMS = ("systrap", "kvm")


def runtime_args(current: list[str], requested: str | None = None) -> list[str]:
    """生成 Docker 的 runsc 参数，保留已选平台并拒绝冲突配置。

    Args:
        current: Docker 已有的 runtimeArgs，空列表表示首次安装。
        requested: 管理员明确指定的平台。未指定时仅为新节点默认选择 systrap。
    """
    if requested is not None and requested not in GVISOR_PLATFORMS:
        raise ValueError("Unsupported runsc --platform option")
    args = current.copy()
    for key, options, default in (
        ("platform", GVISOR_PLATFORMS, requested or "systrap"),
        ("overlay2", ("none",), "none"),
    ):
        prefix = f"--{key}="
        flags = [arg for arg in args if arg.lstrip("-").split("=", 1)[0] == key]
        allowed = {prefix + value for value in options}
        if len(flags) > 1 or any(flag not in allowed for flag in flags):
            raise ValueError(f"Unsupported or ambiguous runsc --{key} option")
        if not flags:
            args.append(prefix + default)
        elif key == "platform" and requested is not None:
            args[args.index(flags[0])] = prefix + requested
    return args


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
