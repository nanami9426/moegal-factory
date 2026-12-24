from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import asyncpg
import httpx

from filesystem_service.app import create_app
from moegal_factory.config import Model, Settings


TEST_UPSTREAM_MODEL_ID = "deepseek-flash"
TEST_MODEL_ID = "deepseek::" + TEST_UPSTREAM_MODEL_ID


@asynccontextmanager
async def test_services(root: Path | None = None, *, model: Model | None = None):
    # Each test gets its own schema, including browser fixtures in concurrent processes.
    config = Settings.load()
    dsn = config.database.test_dsn.get_secret_value()
    if not dsn or urlsplit(dsn).path == urlsplit(config.database.dsn.get_secret_value()).path:
        raise ValueError("请在 harness.toml 中配置独立测试库 database.test_dsn")
    schema = "test_" + uuid4().hex
    admin = await asyncpg.connect(dsn, timeout=5)
    try:
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        url = urlsplit(dsn)
        query = dict(parse_qsl(url.query), search_path=schema)
        scoped = urlunsplit(url._replace(query=urlencode(query)))
        settings = Settings(
            database={"dsn": scoped}, filesystem={"url": "http://files.test", "token": "test-service"},
            model=model if model is not None else Model(
                default_model=TEST_MODEL_ID, DeepSeek={"base_url": "https://upstream.test/v1", "api_key": "test-secret"},
            ),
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
    finally:
        try:
            await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        finally:
            await admin.close()
