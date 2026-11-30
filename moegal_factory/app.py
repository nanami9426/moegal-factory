import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException, Request, Response
from openai import OpenAIError
from pydantic import BaseModel, StringConstraints
from pydantic_ai import Agent
from pydantic_ai.exceptions import AgentRunError, ModelNotFoundError
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models.openai import OpenAIChatModel
from starlette.middleware.base import RequestResponseEndpoint

from .agent import create_agent, create_provider
from .models import ModelCatalog, ModelList


class ChatRequest(BaseModel):
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    session_id: UUID | None = None
    model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] | None = None


class ChatResponse(BaseModel):
    session_id: UUID
    reply: str


@dataclass
class ChatSession:
    history: list[ModelMessage] = field(default_factory=list)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    provider = create_provider()
    async with create_agent(provider) as agent:
        app.state.agent = agent
        app.state.catalog = ModelCatalog(provider)
        app.state.sessions = {}
        yield


app = FastAPI(title="Moegal Factory Agent", lifespan=lifespan)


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


@app.post("/chat", summary="发送消息或继续对话")
async def chat(body: ChatRequest, request: Request) -> ChatResponse:
    agent: Agent[None, str] = request.app.state.agent
    sessions: dict[UUID, ChatSession] = request.app.state.sessions
    session_id = body.session_id
    if session_id is None:
        session_id = uuid4()
        session = ChatSession()
    else:
        session = sessions.get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="会话不存在，请重新开始对话。")

    async with session.lock:
        model = None
        if body.model is not None:
            catalog: ModelCatalog = request.app.state.catalog
            choices = await available_models(catalog, refresh=False)
            if not any(choice.id == body.model for choice in choices.models):
                raise unavailable_model()
            model = OpenAIChatModel(body.model, provider=catalog.provider)

        try:
            result = await agent.run(body.message, message_history=session.history, model=model)
        except AgentRunError as error:
            if body.model is not None and isinstance(error, ModelNotFoundError):
                raise unavailable_model() from None
            raise HTTPException(status_code=502, detail="DeepSeek 调用失败，请稍后重试。") from None

        response = ChatResponse(session_id=session_id, reply=result.output)
        session.history = result.all_messages()
        sessions[session_id] = session
        return response
