import tomllib
from dataclasses import dataclass, field
from pathlib import Path

CONFIG = Path(__file__).with_name("filesystem.toml")


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    workspace_root: Path
    token: str = field(repr=False)

    quota_url: str = ""
    quota_token: str = field(default="", repr=False)

    @classmethod
    def load(cls):
        if not CONFIG.is_file():
            raise FileNotFoundError(f"请先运行 python deploy.py filesystem init，配置 {CONFIG}")
        with CONFIG.open("rb") as stream:
            data = tomllib.load(stream)
        storage = data["filesystem"]
        root = Path(storage["workspace_root"])
        repo = CONFIG.resolve().parents[1]
        if not root.is_absolute() or repo.is_relative_to(root.resolve()) or root.resolve().is_relative_to(repo):
            raise ValueError("workspace_root 必须是仓库外的绝对目录")
        if not storage["token"] or storage["token"] == "GENERATE_ON_INIT":
            raise ValueError("请配置文件服务令牌")
        host, port = data["server"]["host"], data["server"]["port"]
        if not host or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError("无效的监听地址或端口")
        quota = data.get("sandbox", {})
        return cls(host, port, root.resolve(), storage["token"], quota.get("url", ""), quota.get("token", ""))
