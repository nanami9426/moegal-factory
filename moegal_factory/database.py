"""数据库装配入口。旧 PostgreSQL 管理函数的导入路径继续可用。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from .config import Settings
from .profiles import local_database_path
from .storage import Pool
from .storage.postgres import claim_database, harness_pool, initialize
from .storage.sqlite import sqlite_pool

__all__ = ["open_database", "claim_database", "harness_pool", "initialize"]


@asynccontextmanager
async def open_database(settings: Settings) -> AsyncIterator[Pool]:
    """按进程配置打开唯一的业务库，任何错误均直接上报，不回退到另一端。

    Args:
        settings: 已校验的实例配置。本机只连接本地文件，云端与旧部署使用 PostgreSQL。
    """
    mode = settings.runtime.mode if settings.runtime else None
    if mode == "local":
        async with sqlite_pool(local_database_path(settings.database.path)) as local:
            yield local
        return
    async with harness_pool(settings.database.dsn.get_secret_value(), mode) as postgres:
        await initialize(postgres)
        yield postgres
