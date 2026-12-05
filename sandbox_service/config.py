import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DIRECTORY = Path(__file__).resolve().parent
STATE = DIRECTORY / ".local"

@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    control_port: int
    root: Path
    image: str
    account: str
    token: str = field(repr=False)

    @classmethod
    def load(cls):
        with (DIRECTORY / "sandbox.toml").open("rb") as stream:
            data = tomllib.load(stream)
        server, sandbox = data["server"], data["sandbox"]
        if server["host"] != "127.0.0.1" or len(sandbox["token"]) < 32:
            raise ValueError("Sandbox requires a loopback listener and a generated service credential")
        root = Path(sandbox["workspace_root"])
        if not root.is_absolute() or root.resolve() != root or root == Path("/") or root.is_relative_to(DIRECTORY.parent):
            raise ValueError("workspace_root must be a dedicated absolute path outside the checkout")
        return cls(server["host"], server["port"], sandbox["control_port"], root,
                   sandbox["image"], sandbox["filesystem_account"], sandbox["token"])
