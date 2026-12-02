import asyncio
import sqlite3
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from openai import OpenAIError
from pydantic import BaseModel
from pydantic_ai import Agent, Conversation
from pydantic_ai.conversation_store import ConversationConflict
from pydantic_ai.exceptions import AgentRunError, ModelNotFoundError
from pydantic_ai.models.openai import OpenAIChatModel
from starlette.middleware.base import RequestResponseEndpoint

from .auth.http import authenticated_stream, install_auth
from .auth.routes import CurrentUser
from .auth.store import AuthStore
from .database import database_path, migrate_chat_ownership
from .agent import MissingProviderKey, create_agent, create_provider, create_title_agent
from .harness import ChatRun, select_workspace
from .workspaces.files import WorkspaceError
from .workspaces.routes import router as workspace_router
from .workspaces.store import Workspaces
from .models import ModelCatalog, ModelList, ModelOption
from .sessions import MessageInput, SessionDeleted, SessionDetail, SessionList, Sessions, TurnInput, UnknownSession


class ChatRequest(MessageInput):
    session_id: UUID | None = None


class ChatResponse(BaseModel):
    session_id: UUID
    reply: str


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    path = database_path()
    await asyncio.to_thread(migrate_chat_ownership, path)
    app.state.auth = await asyncio.to_thread(AuthStore, path)
    app.state.workspaces = await asyncio.to_thread(Workspaces, path)
    async with AsyncExitStack() as stack:
        try:
            provider = create_provider()
        except MissingProviderKey:
            app.state.agent = app.state.catalog = title_agent = None
        else:
            app.state.agent = await stack.enter_async_context(create_agent(provider))
            title_agent = await stack.enter_async_context(create_title_agent(provider))
            app.state.catalog = ModelCatalog(provider)
        sessions = Sessions(title_agent, app.state.workspaces)
        await asyncio.to_thread(sessions.store.install_workspace_guard)
        app.state.sessions = sessions
        try:
            yield
        finally:
            await sessions.close()


app = FastAPI(title="Moegal Factory Agent", lifespan=lifespan)
install_auth(app)
app.include_router(workspace_router)


@app.exception_handler(WorkspaceError)
async def workspace_error(_request: Request, exc: WorkspaceError) -> JSONResponse:
    return JSONResponse(status_code=exc.status, content={"detail": str(exc)})


@app.exception_handler(UnknownSession)
async def unknown_session(_request: Request, _exc: UnknownSession) -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": "会话不存在。"})


@app.exception_handler(sqlite3.Error)
async def storage_error(_request: Request, _exc: sqlite3.Error) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": "暂时无法读写数据库，请重试。"})


@app.exception_handler(ConversationConflict)
async def changed_session(_request: Request, _exc: ConversationConflict) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": "会话已更新，请重新加载。"})


@app.exception_handler(SessionDeleted)
async def deleted_session(_request: Request, _exc: SessionDeleted) -> JSONResponse:
    return JSONResponse(status_code=410, content={"detail": "这段对话已删除。"})


@app.middleware("http")
async def json_charset(request: Request, call_next: RequestResponseEndpoint) -> Response:
    response = await call_next(request)
    if request.url.path.startswith(("/auth/", "/sessions", "/chat", "/models", "/workspaces")):
        response.headers.setdefault("Cache-Control", "no-store")
    # Windows PowerShell 5.1 reads JSON as Latin-1 when the charset is omitted.
    if response.headers.get("content-type") == "application/json":
        response.headers["content-type"] = "application/json; charset=utf-8"
    return response


async def available_models(catalog: ModelCatalog, *, refresh: bool) -> ModelList:
    try:
        return await catalog.load(refresh=refresh)
    except OpenAIError:
        raise HTTPException(status_code=502, detail="暂时无法获取 DeepSeek 模型列表，请重试。") from None


@app.get("/models", summary="查询可用的 DeepSeek 模型")
async def list_models(request: Request, user: CurrentUser) -> ModelList:
    return await available_models(chat_catalog(request), refresh=True)


def chat_catalog(request: Request) -> ModelCatalog:
    if request.app.state.catalog is None:
        raise HTTPException(503, "聊天服务尚未配置 DeepSeek API Key。")
    return request.app.state.catalog


def unavailable_model() -> HTTPException:
    return HTTPException(
        status_code=422,
        detail={"code": "model_unavailable", "message": "所选模型已不可用，请重新选择。"},
    )


async def select_model(catalog: ModelCatalog, model_id: str | None) -> tuple[ModelOption, OpenAIChatModel | None]:
    if model_id is None:
        return catalog.default_option, None
    choices = await available_models(catalog, refresh=False)
    for option in choices.models:
        if option.id == model_id:
            return option, OpenAIChatModel(model_id, provider=catalog.provider)
    raise unavailable_model()


@app.get("/sessions", summary="按最近活动列出聊天历史")
async def list_sessions(request: Request, user: CurrentUser) -> SessionList:
    sessions: Sessions = request.app.state.sessions
    return await sessions.list(user.id)


@app.get("/sessions/{session_id}", summary="读取会话中可展示的问答")
async def session_detail(session_id: UUID, request: Request, user: CurrentUser) -> SessionDetail:
    sessions: Sessions = request.app.state.sessions
    detail = await sessions.detail(session_id, user.id)
    if detail is None:
        if await asyncio.to_thread(sessions.store.was_deleted, str(session_id), user.id):
            raise HTTPException(status_code=404, detail={"code": "session_deleted", "message": "这段对话已删除。"})
        raise HTTPException(status_code=404, detail="会话不存在。")
    return detail


@app.put("/sessions/{session_id}/turns/{turn_id}", status_code=202, summary="保存提问并开始生成回复")
async def submit_turn(session_id: UUID, turn_id: UUID, body: TurnInput, request: Request, user: CurrentUser) -> SessionDetail:
    sessions: Sessions = request.app.state.sessions
    detail = await sessions.submit(user.id, str(session_id), str(turn_id), body, request.app.state.agent,
                                   lambda: select_model(chat_catalog(request), body.model))
    if detail is None:
        raise HTTPException(status_code=404, detail="会话不存在。")
    return detail


@app.delete("/sessions/{session_id}", status_code=204, summary="删除对话并停止生成")
async def delete_session(session_id: UUID, request: Request, user: CurrentUser) -> Response:
    await request.app.state.sessions.delete(session_id, user.id)
    return Response(status_code=204)


@app.get("/sessions/{session_id}/events", summary="订阅会话快照和回复增量", response_class=StreamingResponse)
async def session_events(session_id: UUID, request: Request, user: CurrentUser) -> StreamingResponse:
    sessions: Sessions = request.app.state.sessions
    if await sessions.store.owned_record(str(session_id), user.id) is None:
        raise HTTPException(status_code=404, detail="会话不存在。")
    events = authenticated_stream(request, sessions.events(session_id, user.id))
    return StreamingResponse(events, media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})


@app.post("/chat", summary="发送消息或继续对话")
async def chat(body: ChatRequest, request: Request, user: CurrentUser) -> ChatResponse:
    sessions: Sessions = request.app.state.sessions
    session_id = body.session_id or uuid4()
    if body.session_id is not None and await sessions.store.owned_record(str(session_id), user.id) is None:
        raise UnknownSession
    try:
        return await sessions.start_reply(str(session_id), generate_chat(body, request, session_id, user.id), user.id,
                                          body.workspace_id if body.session_id is None else None)
    except asyncio.CancelledError:
        if await asyncio.to_thread(sessions.store.was_deleted, str(session_id), user.id):
            raise SessionDeleted(str(session_id)) from None
        raise


async def generate_chat(body: ChatRequest, request: Request, session_id: UUID, owner: str) -> ChatResponse:
    agent: Agent[None, str] = request.app.state.agent
    sessions: Sessions = request.app.state.sessions
    key = str(session_id)
    async with sessions.lock_for(key):
        record = await sessions.store.owned_record(key, owner) if body.session_id else None
        files = await select_workspace(request.app.state.workspaces, owner, record, body.workspace_id,
                                       "workspace_id" in body.model_fields_set)
        if body.session_id is None:
            conversation = Conversation(conversation_id=key)
        else:
            conversation = await sessions.store.load(key, scope=owner)
            if conversation is None:
                raise HTTPException(status_code=404, detail="会话不存在，请重新开始对话。")

        first_answer = not conversation.messages
        existing_title = None
        if first_answer and body.session_id is not None:
            # A durable WebUI session can already contain a question awaiting its first successful reply.
            existing_title = record.title if record else None
        choice, model = await select_model(chat_catalog(request), body.model)

        try:
            run = ChatRun(agent, owner, key, model, files)
            result = await run.reply(body.message, conversation)
        except AgentRunError as error:
            if body.model is not None and isinstance(error, ModelNotFoundError):
                raise unavailable_model() from None
            raise HTTPException(status_code=502, detail="DeepSeek 调用失败，请稍后重试。") from None

        result.response.metadata = {**(result.response.metadata or {}), "moegal_model": choice.model_dump()}
        if files and record is None:
            result.response.metadata["moegal_workspace_id"] = str(files.workspace_id)
        await sessions.store.save(result, scope=owner)
        if first_answer:
            sessions.start_title(key, body.message, result.output, expected_title=existing_title)
        else:
            sessions.notify(key)
        return ChatResponse(session_id=session_id, reply=result.output)
