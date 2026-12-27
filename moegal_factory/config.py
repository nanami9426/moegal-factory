import re
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from .mcp.config import MCPConfig
from .environment import ExecutionEnvironment
from .profiles import ROOT, Mode, local_database_path, profile_path


class Runtime(BaseModel):
    """每个进程固定的能力和数据归属。

    Args:
        mode: local 仅处理本机工作区，cloud 仅处理云端工作区。
        cloud_url: 本机入口允许访问的唯一云端 Harness，可留空。
        web: 是否托管已经构建的网页。
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    mode: Mode
    cloud_url: str = ""
    web: bool = True

    @property
    def environment(self) -> ExecutionEnvironment:
        return "windows" if self.mode == "local" else "sandbox"

    @model_validator(mode="after")
    def validate_cloud(self) -> "Runtime":
        if self.cloud_url:
            url = urlsplit(self.cloud_url)
            if (self.mode != "local" or not url.hostname or url.username is not None
                    or url.path not in ("", "/") or url.query or url.fragment
                    or any(c.isspace() or c == "\\" for c in self.cloud_url)
                    or not (url.scheme == "https" or (
                        url.scheme == "http" and url.hostname in {"127.0.0.1", "localhost", "::1"}
                    ))):
                raise ValueError("仅本机模式可配置 cloud_url，请填写 HTTPS 站点或回环 HTTP 地址。")
            _ = url.port
            self.cloud_url = self.cloud_url.rstrip("/")
        return self


class Database(BaseModel):
    """本机只读取 path，云端及旧部署使用 PostgreSQL DSN。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    path: str = ""
    dsn: SecretStr = SecretStr("")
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
    """Windows PowerShell 的工作目录及后台命令资源限制。

    Args:
        workspace_root: 本机工作区根目录。
        timeout_seconds: 单个后台命令的运行时限。
        max_concurrency: 最多同时运行的后台命令数量。
    """

    model_config = ConfigDict(hide_input_in_errors=True)
    workspace_root: Path = ROOT / ".local" / "windows"
    timeout_seconds: int = Field(default=600, ge=1, le=600)
    max_concurrency: int = Field(default=1, ge=1, le=4)

    @model_validator(mode="after")
    def resolve_root(self) -> "Native":
        if not self.workspace_root.is_absolute():
            self.workspace_root = ROOT / self.workspace_root
        return self


class Settings(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    # 仅旧版 harness.toml 没有 runtime，保留其独立的账号偏好和工作区。
    runtime: Runtime | None = None
    database: Database = Database()
    filesystem: Filesystem = Filesystem()
    server: Server = Server()
    model: Model = Model()
    ssh: Tunnel = Tunnel()
    sandbox: Sandbox = Sandbox()
    native: Native = Native()
    mcp: MCPConfig = MCPConfig()

    @model_validator(mode="after")
    def validate_runtime(self) -> "Settings":
        if self.runtime and self.runtime.mode == "local":
            if self.database.dsn.get_secret_value() or self.database.test_dsn.get_secret_value():
                raise ValueError("本机模式使用 SQLite。请移除 database.dsn 和 test_dsn，使用 database.path。")
            local_database_path(self.database.path)
            if self.server.host not in {"127.0.0.1", "::1", "localhost"}:
                raise ValueError("本机 Harness 只能监听回环地址。")
            if self.filesystem.enabled or self.sandbox.enabled or self.ssh.enabled:
                raise ValueError("本机模式不连接远程文件、沙箱或 SSH 隧道，请配置 runtime.cloud_url。")
            if self.runtime.cloud_url:
                url = urlsplit(self.runtime.cloud_url)
                if (url.hostname in {"127.0.0.1", "localhost", "::1"}
                        and (url.port or (443 if url.scheme == "https" else 80)) == self.server.port):
                    raise ValueError("cloud_url 不能指向本机 Harness 本身。")
        elif self.database.path or not self.database.dsn.get_secret_value():
            raise ValueError("云端与旧版部署需要 PostgreSQL database.dsn，不能使用 database.path。")
        if self.runtime and any(
            config.enabled and config.environment != self.runtime.environment
            for config in self.mcp.servers.values()
        ):
            raise ValueError("启用的 MCP 服务与当前 Harness 的模式不一致。")
        return self

    @classmethod
    def load(cls, mode: Mode | None = None, *, path: Path | None = None) -> "Settings":
        path = path or profile_path(mode)
        if not path.is_file():
            raise FileNotFoundError(f"请先运行 python deploy.py harness init，配置 {path}")
        with path.open("rb") as stream:
            config = tomllib.load(stream)
        expected = mode or {"harness.local.toml": "local", "harness.cloud.toml": "cloud"}.get(path.name)
        if expected and config.get("runtime", {}).get("mode") != expected:
            raise ValueError(f"{path.name} 应设置 runtime.mode = {expected!r}。")
        settings = cls.model_validate(config)
        if settings.sandbox.enabled and not settings.sandbox.token.get_secret_value():
            raise ValueError(f"请在 {path.name} 配置 Sandbox 令牌")
        return settings
