import os
import tomllib
from pathlib import Path

from pydantic import BaseModel, SecretStr


class Database(BaseModel):
    dsn: SecretStr


class Filesystem(BaseModel):
    url: str
    token: SecretStr


class Sandbox(BaseModel):
    enabled: bool = False


class Settings(BaseModel):
    database: Database
    filesystem: Filesystem
    sandbox: Sandbox = Sandbox()

    @classmethod
    def load(cls):
        path = Path(os.environ.get("MOEGAL_CONFIG", "harness.toml"))
        with path.open("rb") as stream:
            settings = cls.model_validate(tomllib.load(stream))
        if settings.sandbox.enabled:
            raise ValueError("Sandbox execution is not implemented")
        return settings
