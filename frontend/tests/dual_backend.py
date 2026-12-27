"""在两个回环端口运行独立的测试 Harness，使用离线模型和临时工作区。"""

import asyncio
import socket
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
import uvicorn
from fastapi import FastAPI
from openai import AsyncOpenAI
from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider

from frontend.tests.streaming_backend import gates, release, upstream
from moegal_factory.app import create_app
from moegal_factory.config import Runtime, Settings
from tests.services import test_database, test_services


@asynccontextmanager
async def serve(app: FastAPI) -> AsyncIterator[str]:
    """启动真实 HTTP 服务，让浏览器经过网关收发 Cookie、附件与增量事件。"""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        async with app.router.lifespan_context(app):
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off", ws="none"))
            task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                async with asyncio.timeout(10):
                    while not server.started:
                        if task.done():
                            await task
                            raise RuntimeError("测试服务启动失败。")
                        await asyncio.sleep(.01)
                yield f"http://127.0.0.1:{port}"
            finally:
                server.should_exit = True
                await asyncio.wait_for(task, 10)


async def main() -> None:
    async with (
        test_database() as local_dsn,
        test_services() as cloud,
        AsyncOpenAI(api_key="offline", base_url="https://offline.test", max_retries=0,
                    http_client=httpx.AsyncClient(transport=httpx.MockTransport(upstream))) as client,
    ):
        provider = OpenAICompatibleProvider("offline-test", openai_client=client)
        with TemporaryDirectory() as folder, patch("moegal_factory.app.create_provider", return_value=provider):
            cloud.runtime = Runtime(mode="cloud", web=False)
            async with serve(create_app(cloud)) as cloud_url:
                settings = Settings(
                    runtime=Runtime(mode="local", cloud_url=cloud_url, web=False),
                    database={"dsn": local_dsn}, native={"workspace_root": Path(folder)}, model=cloud.model,
                )
                local = create_app(settings)
                local.post("/_test/release/{name}")(release)
                async with serve(local) as url:
                    for name, gate in gates.items():
                        if name != "last":
                            gate.set()
                    print(url, flush=True)
                    try:
                        await asyncio.to_thread(sys.stdin.read)
                    finally:
                        gates["last"].set()


if __name__ == "__main__":
    asyncio.run(main())
