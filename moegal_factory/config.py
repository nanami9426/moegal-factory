import tomllib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, SecretStr

ROOT = Path(__file__).resolve().parents[1]


class Database(BaseModel):
    dsn: SecretStr
    test_dsn: SecretStr = SecretStr("")


class Filesystem(BaseModel):
    url: str
    token: SecretStr


class Server(BaseModel):
    host: str = "127.0.0.1"
    port: int = Field(default=5000, ge=1, le=65535)
    public_origin: str = ""
    secure_cookie: bool = False


class Model(BaseModel):
    api_key: SecretStr = SecretStr("")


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


class Settings(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    database: Database
    filesystem: Filesystem
    server: Server = Server()
    model: Model = Model()
    ssh: Tunnel = Tunnel()
    sandbox: Sandbox = Sandbox()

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
