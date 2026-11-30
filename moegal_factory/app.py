import sqlite3
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from openai import OpenAIError
from pydantic import BaseModel, StringConstraints
from pydantic_ai import Agent, Conversation
from pydantic_ai.conversation_store import ConversationConflict
from pydantic_ai.exceptions import AgentRunError, ModelNotFoundError
from pydantic_ai.models.openai import OpenAIChatModel
from starlette.middleware.base import RequestResponseEndpoint

from .agent import create_agent, create_provider, create_title_agent
from .models import ModelCatalog, ModelList
from .sessions import SessionDetail, SessionList, Sessions


class ChatRequest(BaseModel):
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    session_id: UUID | None = None
    model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] | None = None


class ChatResponse(BaseModel):
    session_id: UUID
    reply: str


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    provider = create_provider()
    async with create_agent(provider) as agent, create_title_agent(provider) as title_agent:
        app.state.agent = agent
        app.state.catalog = ModelCatalog(provider)
        sessions = Sessions(title_agent)
        app.state.sessions = sessions
        try:
            yield
        finally:
            await sessions.close()


app = FastAPI(title="Moegal Factory Agent", lifespan=lifespan)


@app.exception_handler(sqlite3.Error)
async def storage_error(_request: Request, _exc: sqlite3.Error) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": "暂时无法读写会话数据库，请重试。"})


@app.exception_handler(ConversationConflict)
async def changed_session(_request: Request, _exc: ConversationConflict) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": "会话已更新，请重新加载。"})


@app.middleware("http")
async def json_charset(request: Request, call_next: RequestResponseEndpoint) -> Response:
    response = await call_next(request)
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
async def list_models(request: Request) -> ModelList:
    return await available_models(request.app.state.catalog, refresh=True)


def unavailable_model() -> HTTPException:
    return HTTPException(
        status_code=422,
        detail={"code": "model_unavailable", "message": "所选模型已不可用，请重新选择。"},
    )


@app.get("/sessions", summary="按最近活动列出聊天历史")
async def list_sessions(request: Request) -> SessionList:
    sessions: Sessions = request.app.state.sessions
    return await sessions.list()


@app.get("/sessions/{session_id}", summary="读取会话中可展示的问答")
async def session_detail(session_id: UUID, request: Request) -> SessionDetail:
    sessions: Sessions = request.app.state.sessions
    detail = await sessions.detail(session_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="会话不存在。")
    return detail


@app.post("/chat", summary="发送消息或继续对话")
async def chat(body: ChatRequest, request: Request) -> ChatResponse:
    agent: Agent[None, str] = request.app.state.agent
    sessions: Sessions = request.app.state.sessions
    session_id = body.session_id or uuid4()
    key = str(session_id)
    async with sessions.lock_for(key):
        if body.session_id is None:
            conversation = Conversation(conversation_id=key)
        else:
            conversation = await sessions.store.load(key)
            if conversation is None:
                raise HTTPException(status_code=404, detail="会话不存在，请重新开始对话。")

        catalog: ModelCatalog = request.app.state.catalog
        choice = catalog.default_option
        model = None
        if body.model is not None:
            choices = await available_models(catalog, refresh=False)
            choice = next((item for item in choices.models if item.id == body.model), None)
            if choice is None:
                raise unavailable_model()
            model = OpenAIChatModel(body.model, provider=catalog.provider)

        try:
            result = await agent.run(body.message, conversation=conversation, model=model)
        except AgentRunError as error:
            if body.model is not None and isinstance(error, ModelNotFoundError):
                raise unavailable_model() from None
            raise HTTPException(status_code=502, detail="DeepSeek 调用失败，请稍后重试。") from None

        result.response.metadata = {**(result.response.metadata or {}), "moegal_model": choice.model_dump()}
        await sessions.store.save(result)
        if body.session_id is None:
            sessions.start_title(key, body.message, result.output)
        return ChatResponse(session_id=session_id, reply=result.output)
