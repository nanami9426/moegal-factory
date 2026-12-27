from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.middleware.base import RequestResponseEndpoint

from .routes import current_token
from ..gateway import API_ROOTS


def install_auth(app: FastAPI) -> None:
    @app.middleware("http")
    async def same_origin_writes(request: Request, call_next: RequestResponseEndpoint):
        runtime = request.app.state.runtime
        if runtime and runtime.mode == "local":
            loopback = {"127.0.0.1", "::1", "localhost"}
            if (request.url.hostname not in loopback or not request.client
                    or request.client.host not in loopback or "x-moegal-proxy" in request.headers):
                return JSONResponse(status_code=403, content={"detail": "只能通过本机回环地址访问。"})
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            allowed = request.app.state.server.public_origin or str(request.base_url).rstrip("/")
            if request.headers.get("sec-fetch-site") == "cross-site" or (origin and origin != allowed):
                return JSONResponse(status_code=403, content={"detail": "请求来源无效。"})
        # 保留原始 API 供直接部署和脚本使用。仅拆除指向自身的前缀，云端代理单独鉴权。
        path = request.scope["path"]
        if path.startswith("/api/"):
            parts = path.split("/", 4)
            if len(parts) < 4 or not runtime or parts[3] not in API_ROOTS:
                return JSONResponse(status_code=404, content={"detail": "接口不存在。"})
            if parts[2] == runtime.mode:
                request.scope["path"] = path.removeprefix(f"/api/{runtime.mode}")
            elif parts[2] != "cloud" or runtime.mode != "local":
                return JSONResponse(status_code=404, content={"detail": "服务位置不匹配。"})
        return await call_next(request)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path in {"/auth/login", "/auth/register"}:
            # Validation errors can contain the rejected input, including passwords.
            return JSONResponse(status_code=422, content={"detail": "请检查用户名和密码的长度。"})
        return await request_validation_exception_handler(request, exc)


async def authenticated_stream(request: Request, events: AsyncGenerator[str, None]) -> AsyncIterator[str]:
    token = current_token(request)
    async with aclosing(events):
        async for event in events:
            # The source also yields idle heartbeats, so quiet streams discover expiration.
            if not await request.app.state.auth.resolve(token):
                return
            yield event
