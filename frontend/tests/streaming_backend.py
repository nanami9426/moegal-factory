"""Run the real chat API with a gated, offline compatible upstream for Playwright."""

import asyncio
import json
import socket
import sys
from unittest.mock import patch

import httpx
import uvicorn
from openai import AsyncOpenAI
from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider

from moegal_factory.app import app
from tests.services import TEST_UPSTREAM_MODEL_ID, test_services

gates = {name: asyncio.Event() for name in ("thinking", "thinking_more", "first", "code", "more", "reading", "resume", "last", "title")}
calls = 0


@app.post("/_test/release/{name}")
async def release(name: str):
    gates[name].set()
    return {"calls": calls}


class Reply(httpx.AsyncByteStream):
    async def __aiter__(self):
        def lines(start, stop):
            return "".join(f"const line{n} = {n};\n" for n in range(start, stop))

        for gate, delta in (
            ("thinking", {"reasoning_content": "先确定场景。"}),
            ("thinking_more", {"reasoning_content": "\n再安排人物出场。"}),
            ("first", {"content": "**第一段**"}),
            ("code", {"content": "\n\n```js\n" + lines(0, 60)}),
            ("more", {"content": lines(60, 85).rstrip("\n")}),
            ("reading", {"content": "\n" + lines(85, 110)}),
            ("resume", {"content": lines(110, 135)}),
            ("last", {"content": lines(135, 145) + "```\n\n第二段。\n\n```js\n" + lines(145, 180) + "```"}),
        ):
            await gates[gate].wait()
            chunk = {"id": "test", "object": "chat.completion.chunk", "created": 1, "model": TEST_UPSTREAM_MODEL_ID,
                     "choices": [{"index": 0, "delta": delta, "finish_reason": "stop" if gate == "last" else None}]}
            yield ("data: " + json.dumps(chunk) + "\n\n").encode()
        yield b"data: [DONE]\n\n"


async def upstream(request: httpx.Request) -> httpx.Response:
    global calls
    if request.url.path == "/models":
        return httpx.Response(200, json={"object": "list", "data": [
            {"id": TEST_UPSTREAM_MODEL_ID, "created": 1, "object": "model", "owned_by": "test",
             "effort": {"supported_levels": ["low", "high", "max"], "default_level": "high"}},
            {"id": "second-model", "created": 1, "object": "model", "owned_by": "test"},
        ]})
    body = json.loads(request.content)
    # 普通聊天和项目聊天共用 write_file。只在测试明确要求保存时模拟工具调用。
    save_file = any(
        msg["role"] == "user" and "保存角色设定" in str(msg["content"]) for msg in body["messages"]
    )
    if save_file and body.get("stream"):
        assert any(tool.get("function", {}).get("name") == "write_file" for tool in body.get("tools", []))
        if body["messages"][-1]["role"] == "tool":
            delta, finish = {"reasoning_content": "核对写入结果。", "content": "已保存角色设定"}, "stop"
        else:
            args = {"path": "角色/主角.md", "content": "小夏是一名动画师。", "expected_version": None}
            delta = {
                "reasoning_content": "先整理角色设定。",
                "tool_calls": [{
                    "index": 0, "id": "write1", "type": "function",
                    "function": {"name": "write_file", "arguments": json.dumps(args)},
                }],
            }
            finish = "tool_calls"
        chunk = {"id": "project", "object": "chat.completion.chunk", "created": 1, "model": TEST_UPSTREAM_MODEL_ID,
                 "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                              content=("data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n").encode())
    if body.get("stream"):
        calls += 1
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Reply())
    await gates["title"].wait()
    return httpx.Response(200, json={"id": "title", "object": "chat.completion", "created": 1, "model": TEST_UPSTREAM_MODEL_ID,
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "海边的夏天"}}]})


async def main():
    async with test_services(), AsyncOpenAI(api_key="offline", base_url="https://offline.test", max_retries=0,
                           http_client=httpx.AsyncClient(transport=httpx.MockTransport(upstream))) as client:
        provider = OpenAICompatibleProvider("offline-test", openai_client=client)
        with (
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
