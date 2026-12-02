import asyncio
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from ..auth.http import authenticated_stream
from ..auth.routes import CurrentUser
from ..sessions import SessionDetail, SessionList, Sessions, TurnInput
from .model_selection import chat_catalog, select_model

router = APIRouter(prefix="/sessions")


@router.get("", summary="按最近活动列出聊天历史")
async def list_sessions(request: Request, user: CurrentUser) -> SessionList:
    sessions: Sessions = request.app.state.sessions
    return await sessions.list(user.id)


@router.get("/{session_id}", summary="读取会话中可展示的问答")
async def session_detail(session_id: UUID, request: Request, user: CurrentUser) -> SessionDetail:
    sessions: Sessions = request.app.state.sessions
    detail = await sessions.detail(session_id, user.id)
    if detail is None:
        if await asyncio.to_thread(sessions.store.was_deleted, str(session_id), user.id):
            raise HTTPException(status_code=404, detail={"code": "session_deleted", "message": "这段对话已删除。"})
        raise HTTPException(status_code=404, detail="会话不存在。")
    return detail


@router.put("/{session_id}/turns/{turn_id}", status_code=202, summary="保存提问并开始生成回复")
async def submit_turn(session_id: UUID, turn_id: UUID, body: TurnInput, request: Request, user: CurrentUser) -> SessionDetail:
    sessions: Sessions = request.app.state.sessions
    detail = await sessions.submit(user.id, str(session_id), str(turn_id), body, request.app.state.agent,
                                   lambda: select_model(chat_catalog(request), body.model))
    if detail is None:
        raise HTTPException(status_code=404, detail="会话不存在。")
    return detail


@router.delete("/{session_id}", status_code=204, summary="删除对话并停止生成")
async def delete_session(session_id: UUID, request: Request, user: CurrentUser) -> Response:
    await request.app.state.sessions.delete(session_id, user.id)
    return Response(status_code=204)


@router.get("/{session_id}/events", summary="订阅会话快照和回复增量", response_class=StreamingResponse)
async def session_events(session_id: UUID, request: Request, user: CurrentUser) -> StreamingResponse:
    sessions: Sessions = request.app.state.sessions
    if await sessions.store.owned_record(str(session_id), user.id) is None:
        raise HTTPException(status_code=404, detail="会话不存在。")
    events = authenticated_stream(request, sessions.events(session_id, user.id))
    return StreamingResponse(events, media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})
