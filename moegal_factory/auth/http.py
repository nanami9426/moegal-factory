import asyncio
import os
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.middleware.base import RequestResponseEndpoint

from .routes import current_token, router


def install_auth(app: FastAPI) -> None:
    app.include_router(router)

    @app.middleware("http")
    async def same_origin_writes(request: Request, call_next: RequestResponseEndpoint):
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            allowed = os.environ.get("MOEGAL_PUBLIC_ORIGIN") or str(request.base_url).rstrip("/")
            if request.headers.get("sec-fetch-site") == "cross-site" or (origin and origin != allowed):
                return JSONResponse(status_code=403, content={"detail": "请求来源无效。"})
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
            if not await asyncio.to_thread(request.app.state.auth.resolve, token):
                return
            yield event

