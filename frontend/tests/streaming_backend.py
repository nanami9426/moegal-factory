"""Run the real chat API with a gated, offline DeepSeek transport for Playwright."""

import asyncio
import json
import os
import socket
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
import uvicorn
from openai import AsyncOpenAI
from pydantic_ai.providers.deepseek import DeepSeekProvider

from moegal_factory.agent import DEFAULT_MODEL
from moegal_factory.app import app

gates = {name: asyncio.Event() for name in ("first", "last", "title")}
calls = 0


@app.post("/_test/release/{name}")
async def release(name: str):
    gates[name].set()
    return {"calls": calls}


class Reply(httpx.AsyncByteStream):
    async def __aiter__(self):
        for gate, text, finish in (("first", "**第一段**", None), ("last", "，第二段。", "stop")):
            await gates[gate].wait()
            chunk = {"id": "test", "object": "chat.completion.chunk", "created": 1, "model": DEFAULT_MODEL,
                     "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": finish}]}
            yield ("data: " + json.dumps(chunk) + "\n\n").encode()
        yield b"data: [DONE]\n\n"


async def upstream(request: httpx.Request):
    global calls
    if request.url.path == "/models":
        return httpx.Response(200, json={"object": "list", "data": [
            {"id": DEFAULT_MODEL, "created": 1, "object": "model", "owned_by": "test"}]})
    if json.loads(request.content).get("stream"):
        calls += 1
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Reply())
    await gates["title"].wait()
    return httpx.Response(200, json={"id": "title", "object": "chat.completion", "created": 1, "model": DEFAULT_MODEL,
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "海边的夏天"}}]})


async def main():
    async with AsyncOpenAI(api_key="offline", base_url="https://offline.test", max_retries=0,
                           http_client=httpx.AsyncClient(transport=httpx.MockTransport(upstream))) as client:
        provider = DeepSeekProvider(openai_client=client)
        with (
            TemporaryDirectory() as folder,
            patch.dict(os.environ, {"MOEGAL_DB_PATH": str(Path(folder) / "chat.sqlite3")}),
            patch("moegal_factory.app.create_provider", return_value=provider),
            socket.socket() as sock,
        ):
            sock.bind(("127.0.0.1", 0))
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", ws="none"))
            task = asyncio.create_task(server.serve(sockets=[sock]))
            while not server.started:
                await asyncio.sleep(.01)
            print(f"http://127.0.0.1:{sock.getsockname()[1]}", flush=True)
            try:
                # Playwright owns stdin. Closing it shuts down the fixture and releases its database.
                await asyncio.to_thread(sys.stdin.read)
            finally:
                for gate in gates.values():
                    gate.set()
                server.should_exit = True
                await task


if __name__ == "__main__":
    asyncio.run(main())
