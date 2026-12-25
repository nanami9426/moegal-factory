import re
import sys
import tomllib
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

ROOT = Path(__file__).resolve().parents[1]


class Database(BaseModel):
    dsn: SecretStr
    test_dsn: SecretStr = SecretStr("")


class Filesystem(BaseModel):
    url: str = "http://127.0.0.1:5001"
    token: SecretStr = SecretStr("")

    @property
    def enabled(self) -> bool:
        return self.token.get_secret_value() not in ("", "CHANGE_ME")


class Server(BaseModel):
    host: str = "127.0.0.1"
    port: int = Field(default=5000, ge=1, le=65535)
    public_origin: str = ""
    secure_cookie: bool = False


class Upstream(BaseModel):
    """一个上游模型服务的连接设置。

    Args:
        base_url: 上游 API 根地址。
        api_key: 服务端认证密钥，留空时不启用该供应商。
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    base_url: str = ""
    api_key: SecretStr = SecretStr("")

    @model_validator(mode="after")
    def validate_upstream(self) -> "Upstream":
        self.base_url = self.base_url.strip().rstrip("/")
        if self.enabled and not self.base_url:
            raise ValueError("请配置该供应商的 base_url（上游 API 根地址）")
        if self.base_url:
            try:
                url = urlsplit(self.base_url)
                valid = (url.scheme in {"http", "https"} and bool(url.hostname)
                         and not any(char.isspace() for char in self.base_url)
                         and url.username is None and not url.query and not url.fragment
                         and not url.path.endswith(("/models", "/chat/completions", "/responses")))
                _ = url.port
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("base_url 必须是 HTTP(S) API 根地址，不含凭据、查询参数或具体接口路径")
        return self

    @property
    def enabled(self) -> bool:
        return bool(self.api_key.get_secret_value().strip())


class Model(BaseModel):
    """全局默认模型与同级的供应商命名表，例如 [model.OpenAI]。

    Args:
        default_model: 缺省聊天及标题生成使用的供应商::模型 ID。
        **providers: 以供应商名称为键、地址和密钥为值的命名表。
    """

    model_config = ConfigDict(extra="allow", hide_input_in_errors=True)
    __pydantic_extra__: dict[str, Upstream] = Field(init=False)
    default_model: str = ""

    @property
    def providers(self) -> dict[str, Upstream]:
        return self.__pydantic_extra__ or {}

    @model_validator(mode="after")
    def validate_providers(self) -> "Model":
        self.default_model = self.default_model.strip()
        providers: dict[str, Upstream] = {}
        for name, config in self.providers.items():
            key = name.casefold()
            if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name)
                    or key in {"models", "providers", "provider", "api_key", "base_url", "name", "default_model"}):
                raise ValueError("请使用 [model.供应商名称] 命名表，供应商名称仅允许字母、数字、下划线和连字符")
            if key in providers:
                raise ValueError("供应商名称不能重复（不区分大小写）")
            providers[key] = config
        if any(item.enabled for item in providers.values()):
            prefix, separator, upstream_id = self.default_model.partition("::")
            if not separator or not upstream_id or prefix.casefold() not in providers or not providers[prefix.casefold()].enabled:
                raise ValueError("model.default_model 必须采用 已启用的供应商名称::模型ID 格式")
            self.default_model = f"{prefix.casefold()}::{upstream_id}"
        return self


class Tunnel(BaseModel):
    enabled: bool = False
    host: str = ""
    user: str = "moegal-forward"
    port: int = Field(default=22, ge=1, le=65535)
    database_port: int = Field(default=5432, ge=1, le=65535)
    sandbox_port: int = Field(default=5002, ge=1, le=65535)
    filesystem_port: int = Field(default=5001, ge=1, le=65535)


class Sandbox(BaseModel):
    url: str = "http://127.0.0.1:5002"
    token: SecretStr = SecretStr("")
    enabled: bool = False


class Native(BaseModel):
    """本机 Worker 的工作目录和资源限制。

    Args:
        workspace_root: 本机命令的工作目录根路径，项目和普通聊天各用独立目录。
        timeout_seconds: 单个本机后台进程的运行时限。
        max_concurrency: 最多同时运行的本机后台任务数量。
        tasks: 管理员登记的任务类型及对应的固定程序和参数。
        task_timeouts: 按已登记任务类型覆盖运行时限，单位为秒。
    """

    model_config = ConfigDict(hide_input_in_errors=True)
    workspace_root: Path = ROOT / ".local" / "windows"
    timeout_seconds: int = Field(default=600, ge=1, le=600)
    max_concurrency: int = Field(default=1, ge=1, le=4)
    tasks: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    task_timeouts: dict[str, Annotated[int, Field(strict=True, ge=1)]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_registration(self) -> "Native":
        if not self.workspace_root.is_absolute():
            self.workspace_root = ROOT / self.workspace_root
        if self.task_timeouts.keys() - self.tasks.keys():
            raise ValueError("只能为已登记的本机程序设置独立时限。")
        for kind, argv in self.tasks.items():
            if kind in {"shell", "windows.shell"} or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,127}", kind):
                raise ValueError("本机任务类型无效，命令类型由系统管理。")
            if not argv or not Path(argv[0]).is_absolute() or any("\x00" in arg for arg in argv):
                raise ValueError("本机任务必须登记程序的绝对路径和固定参数。")
            if sys.platform == "win32" and Path(argv[0]).suffix.lower() != ".exe":
                raise ValueError("本机程序必须是可直接运行的 .exe 文件。")
        return self


class Settings(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    database: Database
    filesystem: Filesystem = Filesystem()
    server: Server = Server()
    model: Model = Model()
    ssh: Tunnel = Tunnel()
    sandbox: Sandbox = Sandbox()
    native: Native = Native()

    @classmethod
    def load(cls):
        path = ROOT / "harness.toml"
        if not path.is_file():
            raise FileNotFoundError(f"请先运行 python deploy.py harness init，配置 {path}")
        with path.open("rb") as stream:
            settings = cls.model_validate(tomllib.load(stream))
        if settings.sandbox.enabled and not settings.sandbox.token.get_secret_value():
            raise ValueError("请在 harness.toml 配置 Sandbox 令牌")
        return settings
