from collections.abc import AsyncIterator
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import asyncpg
import httpx
from pydantic import SecretStr

from filesystem_service.app import create_app
from moegal_factory.config import Model, Runtime, Settings
from moegal_factory.profiles import ROOT, profile_path


TEST_UPSTREAM_MODEL_ID = "deepseek-flash"
TEST_MODEL_ID = "deepseek::" + TEST_UPSTREAM_MODEL_ID


def live_cloud_settings() -> Settings:
    """真实节点联调使用云端配置。旧部署仍读取原有配置。"""
    return Settings.load("cloud") if profile_path("cloud").is_file() else Settings.load(path=ROOT / "harness.toml")


def local_settings(folder: Path, *, model: Model | None = None, cloud_url: str = "") -> Settings:
    """构造完全独立的本机测试配置，运行时不读取开发者配置或访问 PostgreSQL。

    Args:
        folder: 当前用例独占的临时目录。
        model: 可选的离线模型配置。
        cloud_url: 仅双实例联调时提供的测试云端地址。
    """
    return Settings(
        runtime=Runtime(mode="local", cloud_url=cloud_url, web=False),
        database={"path": str(folder / "database" / "moegal.db")},
        native={"workspace_root": folder / "workspaces"},
        model=model or Model(),
    )


@asynccontextmanager
async def test_database() -> AsyncIterator[str]:
    """为单个 Harness 提供隔离的测试表，允许一个用例同时打开多个实例。"""
    # Each test gets its own schema, including browser fixtures in concurrent processes.
    config = live_cloud_settings()
    dsn = config.database.test_dsn.get_secret_value()
    if not dsn or urlsplit(dsn).path == urlsplit(config.database.dsn.get_secret_value()).path:
        raise ValueError("请在云端 Harness 配置中配置独立测试库 database.test_dsn")
    schema = "test_" + uuid4().hex
    admin = await asyncpg.connect(dsn, timeout=5)
    try:
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        url = urlsplit(dsn)
        query = dict(parse_qsl(url.query), search_path=schema)
        scoped = urlunsplit(url._replace(query=urlencode(query)))
        yield scoped
    finally:
        try:
            await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        finally:
            await admin.close()


@asynccontextmanager
async def test_services(
    root: Path | None = None, *, model: Model | None = None, local: bool = False,
) -> AsyncIterator[Settings]:
    """启动测试所需的隔离存储。SQLite 分支不读取任何 PostgreSQL 配置。

    Args:
        root: 文件服务的可选临时根目录。
        model: 测试模型配置，默认使用离线上游。
        local: 使用本机身份、SQLite 和进程内文件服务，并禁止打开 PostgreSQL 连接。
    """
    if model is None:
        model = Model(default_model=TEST_MODEL_ID, DeepSeek={"base_url": "https://upstream.test/v1", "api_key": "test-secret"})
    if local:
        with TemporaryDirectory() as folder, ExitStack() as stack:
            settings = local_settings(Path(folder), model=model)
            # 用未启用的节点令牌验证与云端相同的轨迹脱敏行为。
            settings.sandbox.token = SecretStr("test-service")
            stack.enter_context(patch("moegal_factory.app.Settings.load", return_value=settings))
            for name in ("asyncpg.connect", "asyncpg.create_pool"):
                stack.enter_context(patch(name, side_effect=AssertionError("本机不应连接 PostgreSQL")))
            yield settings
        return
    async with test_database() as scoped:
        settings = Settings(
            database={"dsn": scoped}, filesystem={"url": "http://files.test", "token": "test-service"},
            model=model,
        )
        with TemporaryDirectory() as folder:
            settings.native.workspace_root = Path(folder) / "windows"
            fs = create_app(root or Path(folder), "test-service")

            def client(_):
                return httpx.AsyncClient(base_url="http://files.test", transport=httpx.ASGITransport(app=fs),
                                         headers={"Authorization": "Bearer test-service"})

            async with fs.router.lifespan_context(fs):
                with patch("moegal_factory.app.Settings.load", return_value=settings), patch(
                    "moegal_factory.app.filesystem_client", side_effect=client
                ):
                    yield settings


async def sign_in(client: httpx.AsyncClient, local: bool, name: str = "tester") -> str:
    """通过相应的 HTTP 登录接口获得测试账号 ID。"""
    if local:
        response = await client.post(
            "/auth/local-session", headers={"X-Moegal-Local": "1", "Origin": str(client.base_url).rstrip("/")},
        )
    else:
        response = await client.post("/auth/register", json={"username": name, "password": "test-password"})
    return response.raise_for_status().json()["id"]
