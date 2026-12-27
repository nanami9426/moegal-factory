from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from pydantic_ai.conversation_store import ConversationConflict
from starlette.middleware.base import RequestResponseEndpoint

from .chat.store import SessionDeleted, UnknownSession
from .storage import DATABASE_ERRORS
from filesystem_service.contracts import WorkspaceError


def install_http_handlers(app: FastAPI) -> None:
    @app.exception_handler(WorkspaceError)
    async def workspace_error(_request: Request, exc: WorkspaceError) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content={"detail": str(exc)})

    @app.exception_handler(UnknownSession)
    async def unknown_session(_request: Request, _exc: UnknownSession) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": "会话不存在。"})

    @app.exception_handler(TimeoutError)
    @app.exception_handler(ConnectionError)
    async def storage_error(_request: Request, _exc: Exception) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": "暂时无法读写数据库，请重试。"})

    for error in DATABASE_ERRORS:
        app.add_exception_handler(error, storage_error)

    @app.exception_handler(ConversationConflict)
    async def changed_session(_request: Request, _exc: ConversationConflict) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": "会话已更新，请重新加载。"})

    @app.exception_handler(SessionDeleted)
    async def deleted_session(_request: Request, _exc: SessionDeleted) -> JSONResponse:
        return JSONResponse(status_code=410, content={"detail": "这段对话已删除。"})

    @app.middleware("http")
    async def json_charset(request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        if request.url.path.startswith(("/api/", "/auth/", "/sessions", "/tasks", "/chat", "/models", "/workspaces", "/uploads")):
            response.headers.setdefault("Cache-Control", "no-store")
        # Windows PowerShell 5.1 reads JSON as Latin-1 when the charset is omitted.
        if response.headers.get("content-type") == "application/json":
            response.headers["content-type"] = "application/json; charset=utf-8"
        return response
