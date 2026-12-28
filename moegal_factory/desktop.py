"""桌面进程专用控制通道。只读取父进程持有的管道，不提供 HTTP 退出接口。"""

import asyncio
import json
import logging
import os
import secrets
import socket
import sys
from typing import TextIO

import uvicorn
from fastapi import FastAPI
from starlette.responses import JSONResponse
from starlette.types import Message, Receive, Scope, Send

from .app import create_app
from .config import ROOT, Settings


class DesktopControl:
    """跟踪写请求，在桌面请求退出时检查本机工作量。

    Args:
        app: 仅本机模式的 FastAPI 应用。普通命令行和云端部署不装载该控制器。
    """

    def __init__(self, app: FastAPI) -> None:
        self.app = app
        self.instance = secrets.token_hex(16)
        self.writes = 0
        self.stopping = False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """在响应流结束后才释放写入计数，包括文件上传和经本机代理的请求。

        Args:
            scope: 当前 ASGI 请求。
            receive: 读取请求内容的回调。
            send: 向客户端发送响应的回调。
        """
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if self.stopping:
            await JSONResponse({"detail": "本机服务正在退出。"}, status_code=503)(scope, receive, send)
            return
        if scope["path"] == "/auth/runtime":
            async def identify(message: Message) -> None:
                if message["type"] == "http.response.start":
                    # 非凭据，仅供父进程比对管道与 HTTP 上的实例，避免误连同端口的其他进程。
                    message["headers"].append((b"x-moegal-instance", self.instance.encode("ascii")))
                await send(message)

            await self.app(scope, receive, identify)
            return
        writing = scope["method"] not in {"GET", "HEAD", "OPTIONS"}
        self.writes += int(writing)
        try:
            await self.app(scope, receive, send)
        finally:
            self.writes -= int(writing)

    async def try_exit(self) -> dict[str, str | int]:
        """在同一个事件循环里检查工作量，并在空闲时停止接收新操作。"""
        sessions = self.app.state.sessions
        jobs = await sessions.jobs.unfinished_count()
        replies = sessions.active_reply_count()
        if jobs or replies or self.writes:
            return {"event": "busy", "jobs": jobs, "replies": replies, "writes": self.writes}
        self.stopping = True
        return {"event": "stopping"}


def report(output: TextIO, **data: str | int) -> None:
    """仅通过父进程管道发送一条控制消息。

    Args:
        output: 保留的原始标准输出流。
        **data: 事件和有限的状态字段，不含聊天记录或配置。
    """
    print(json.dumps(data, ensure_ascii=True), file=output, flush=True)


async def listen(
    control: DesktopControl,
    server: uvicorn.Server,
    output: TextIO,
) -> None:
    """只在 Uvicorn 完成初始化和端口监听后报告就绪。

    Args:
        control: 当前进程的活动计数器。
        server: 负责优雅停止和清理资源的服务。
        output: 父进程接收状态的管道。
    """
    while not server.started:
        await asyncio.sleep(0.05)
    report(output, event="ready", instance=control.instance)
    while not server.should_exit:
        command = await asyncio.to_thread(sys.stdin.readline)
        if command == "try_exit\n":
            try:
                result = await asyncio.wait_for(control.try_exit(), timeout=3)
            except Exception:
                logging.getLogger(__name__).exception("无法确认退出前的工作量")
                report(output, event="unknown")
                continue
            report(output, **result)
            if not control.stopping:
                continue
        elif command in ("", "stop\n"):
            # 文件尾意味着宿主已关闭管道，不能留下无人管理的调度器。
            control.stopping = True
            if command:
                report(output, event="stopping")
        else:
            continue
        server.should_exit = True


async def serve(settings: Settings, output: TextIO) -> None:
    """先独占配置端口再打开 SQLite，避免端口冲突时误启动第二个调度器。

    Args:
        settings: 已验证的本机设置。
        output: 桌面进程的专用消息管道。
    """
    if not settings.runtime or settings.runtime.mode != "local":
        raise ValueError("桌面端只能管理本机服务。")
    if settings.runtime.web and not (ROOT / "frontend/dist/index.html").is_file():
        report(output, event="missing_web")
        return
    address = settings.server
    family = socket.AF_INET6 if address.host == "::1" else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as listener:
        if os.name == "nt":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            listener.bind((address.host, address.port))
        except OSError:
            report(output, event="port_busy")
            return
        control = DesktopControl(create_app(settings))
        server = uvicorn.Server(uvicorn.Config(
            control, proxy_headers=False, access_log=False, timeout_graceful_shutdown=5,
        ))
        channel = asyncio.create_task(listen(control, server, output))
        try:
            await server.serve(sockets=[listener])
        finally:
            channel.cancel()
            await asyncio.gather(channel, return_exceptions=True)
