"""浏览器离线验证。用真实的 SQLite、文件和 HTTP，仅模型返回固定的测试响应。"""

import asyncio
import sys
from unittest.mock import patch

import httpx
from openai import AsyncOpenAI
from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider

from frontend.tests.dual_backend import serve
from frontend.tests.streaming_backend import gates, upstream
from moegal_factory.app import create_app
from tests.services import test_services


def offline(event: str, args: tuple[object, ...]) -> None:
    """测试进程只接受浏览器传入的请求，不允许对外连库、访问节点或启动 WSL。"""
    if event in {"socket.connect", "subprocess.Popen", "os.system"}:
        raise AssertionError(f"本机离线测试意外调用 {event}")


async def main() -> None:
    sys.addaudithook(offline)
    async with (
        test_services(local=True) as settings,
        AsyncOpenAI(
            api_key="offline", base_url="https://offline.test", max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
        ) as client,
    ):
        provider = OpenAICompatibleProvider("offline-test", openai_client=client)
        for gate in gates.values():
            gate.set()
        with patch("moegal_factory.app.create_provider", return_value=provider):
            async with serve(create_app(settings)) as url:
                print(url, flush=True)
                await asyncio.to_thread(sys.stdin.read)


if __name__ == "__main__":
    asyncio.run(main())
