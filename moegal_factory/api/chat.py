import asyncio
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from pydantic_ai import Agent, Conversation
from pydantic_ai.exceptions import AgentRunError, ModelNotFoundError

from ..auth.routes import CurrentUser
from ..harness import ChatRun, select_workspace
from ..sessions import MessageInput, SessionDeleted, Sessions, UnknownSession
from .model_selection import chat_catalog, select_model, unavailable_model

router = APIRouter()


class ChatRequest(MessageInput):
    session_id: UUID | None = None


class ChatResponse(BaseModel):
    session_id: UUID
    reply: str


@router.post("/chat", summary="发送消息或继续对话")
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
