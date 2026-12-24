from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic_ai.exceptions import AgentRunError, ModelNotFoundError

from filesystem_service.contracts import DirectoryEntry, TextFile
from ..auth.http import authenticated_stream
from ..auth.routes import CurrentUser
from ..environment import ExecutionEnvironment
from ..harness.compaction import ContextWindowFull
from ..harness.policy import model_request_rejected
from ..models.selection import chat_catalog, select_model, unavailable_model
from .schemas import (
    ChatRequest, ChatResponse, CompactRequest, RenameSession, SessionDetail, SessionList, SessionSummary,
    StopReceipt, TurnInput,
)
from .service import Sessions

router = APIRouter()


@router.post("/chat", summary="发送消息或继续对话")
async def chat(body: ChatRequest, request: Request, user: CurrentUser) -> ChatResponse:
    sessions: Sessions = request.app.state.sessions
    try:
        result = await sessions.reply(
            user.id, body, request.app.state.agent,
            lambda: select_model(chat_catalog(request), body.model, body.reasoning_effort),
            request.app.state.catalog,
        )
    except ContextWindowFull as error:
        raise HTTPException(422, detail={"code": "context_window_full", "message": str(error)}) from None
    except AgentRunError as error:
        if body.model is not None and isinstance(error, ModelNotFoundError):
            raise unavailable_model() from None
        if model_request_rejected(error):
            raise HTTPException(422, detail={
                "code": "model_request_rejected", "message": "模型请求被拒绝，请检查请求参数或切换模型。",
            }) from None
        raise HTTPException(status_code=502, detail="上游模型调用失败，请稍后重试。") from None
    if result is None:
        raise HTTPException(status_code=404, detail="会话不存在，请重新开始对话。")
    return result


@router.get("/sessions", summary="按最近活动列出聊天历史")
async def list_sessions(request: Request, user: CurrentUser) -> SessionList:
    sessions: Sessions = request.app.state.sessions
    return await sessions.list(user.id)


@router.get("/sessions/{session_id}", summary="读取会话中可展示的问答")
async def session_detail(session_id: UUID, request: Request, user: CurrentUser) -> SessionDetail:
    sessions: Sessions = request.app.state.sessions
    detail = await sessions.detail(session_id, user.id)
    if detail is None:
        if await sessions.store.was_deleted(str(session_id), user.id):
            raise HTTPException(status_code=404, detail={"code": "session_deleted", "message": "这段对话已删除。"})
        raise HTTPException(status_code=404, detail="会话不存在。")
    return detail


@router.get("/sessions/{session_id}/files", summary="浏览会话所属工作区")
async def session_directory(
    session_id: UUID,
    request: Request,
    user: CurrentUser,
    path: str = "",
    execution_environment: ExecutionEnvironment | None = None,
) -> list[DirectoryEntry]:
    sessions: Sessions = request.app.state.sessions
    files = await sessions.workspace_for_session(user.id, session_id, execution_environment)
    return await files.list_directory(path)


@router.get("/sessions/{session_id}/file", summary="读取会话工作区文本")
async def session_file(
    session_id: UUID,
    path: str,
    request: Request,
    user: CurrentUser,
    execution_environment: ExecutionEnvironment | None = None,
) -> TextFile:
    sessions: Sessions = request.app.state.sessions
    files = await sessions.workspace_for_session(user.id, session_id, execution_environment)
    return await files.read_file(path)


@router.patch("/sessions/{session_id}", summary="重命名会话")
async def rename_session(
    session_id: UUID,
    body: RenameSession,
    request: Request,
    user: CurrentUser,
) -> SessionSummary:
    sessions: Sessions = request.app.state.sessions
    return await sessions.rename(session_id, user.id, body.title)


@router.put("/sessions/{session_id}/turns/{turn_id}", status_code=202, summary="保存提问并开始生成回复")
async def submit_turn(session_id: UUID, turn_id: UUID, body: TurnInput, request: Request, user: CurrentUser) -> SessionDetail:
    sessions: Sessions = request.app.state.sessions
    detail = await sessions.submit(user.id, str(session_id), str(turn_id), body, request.app.state.agent,
                                   lambda: select_model(chat_catalog(request), body.model, body.reasoning_effort))
    if detail is None:
        raise HTTPException(status_code=404, detail="会话不存在。")
    return detail


@router.post("/sessions/{session_id}/compact", status_code=202, summary="压缩当前会话的模型上下文")
async def compact(session_id: UUID, body: CompactRequest, request: Request, user: CurrentUser) -> SessionDetail:
    catalog = chat_catalog(request)
    return await request.app.state.sessions.request_compaction(
        user.id, str(session_id), str(body.request_id), lambda: select_model(catalog, body.model),
        request.app.state.agent, catalog)


@router.put("/sessions/{session_id}/stops/{operation_id}", summary="中止当前聊天的回复和任务")
async def stop_chat(session_id: UUID, operation_id: UUID, request: Request, user: CurrentUser) -> StopReceipt:
    return await request.app.state.sessions.stop(user.id, str(session_id), str(operation_id))


@router.delete("/sessions/{session_id}/queued-messages/{turn_id}", status_code=204, summary="取消待发送消息")
async def cancel_message(session_id: UUID, turn_id: UUID, request: Request, user: CurrentUser) -> Response:
    await request.app.state.sessions.cancel_message(user.id, str(session_id), str(turn_id))
    return Response(status_code=204)


@router.get("/sessions/{session_id}/tasks/{job}/logs")
async def task_logs(session_id: UUID, job: UUID, request: Request, user: CurrentUser, after: int = 0):
    return await request.app.state.sessions.jobs.logs(user.id, str(session_id), str(job), max(0, after))


async def session_traces(request, session_id, user):
    sessions = request.app.state.sessions
    if not await sessions.store.owned_record(str(session_id), user.id):
        raise HTTPException(404, "会话不存在。")
    return sessions.traces


@router.get("/sessions/{session_id}/trajectory")
async def trajectory(session_id: UUID, request: Request, user: CurrentUser,
                     before: str | None = None, limit: int = Query(default=50, ge=1, le=100)):
    traces = await session_traces(request, session_id, user)
    return await traces.page(str(session_id), before, limit)


@router.get("/sessions/{session_id}/trajectory/events")
async def trajectory_events(session_id: UUID, request: Request, user: CurrentUser,
                            after: int = Query(default=0, ge=0, le=2**63-1)):
    traces = await session_traces(request, session_id, user)
    last = request.headers.get("last-event-id", "")
    if last.isascii() and last.isdecimal() and len(last) <= 19 and int(last) < 2**63:
        after = max(after, int(last))
    return StreamingResponse(authenticated_stream(request, traces.events(str(session_id), after)), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})


@router.get("/sessions/{session_id}/trajectory/{event_id}")
async def trajectory_detail(session_id: UUID, event_id: str, request: Request, user: CurrentUser,
                            after_chunk: int = Query(default=0, ge=0, le=2**63-1), include_input: bool = True):
    traces = await session_traces(request, session_id, user)
    if item := await traces.detail(str(session_id), event_id, after_chunk, include_input):
        return item
    raise HTTPException(404, "轨迹记录不存在。")


@router.get("/sessions/{session_id}/trajectory/{event_id}/images/{slot}")
async def trajectory_image(
    session_id: UUID, event_id: str, slot: int, request: Request, user: CurrentUser,
) -> Response:
    """按本次请求的图片顺序读取当时发送的字节。"""
    traces = await session_traces(request, session_id, user)
    result = await traces.request_image(str(session_id), event_id, slot)
    if result is None:
        raise HTTPException(404, "图片已删除或没有保存内容。")
    data, mime = result
    return Response(data, media_type=mime, headers={"Cache-Control": "private, no-store",
                                                   "X-Content-Type-Options": "nosniff"})


@router.get("/sessions/{session_id}/trajectory/{event_id}/request.json")
async def trajectory_request(
    session_id: UUID, event_id: str, request: Request, user: CurrentUser,
) -> Response:
    """导出该事件采集的请求 JSON，按图片块位置还原 Base64 并沿用轨迹脱敏。"""
    traces = await session_traces(request, session_id, user)
    payload = await traces.export_request(str(session_id), event_id)
    if payload is None:
        raise HTTPException(409, "此请求缺少完整记录，仍可查看轨迹摘要。")
    return JSONResponse(payload, headers={"Cache-Control": "private, no-store",
                                          "Content-Disposition": 'attachment; filename="model-request.json"'})


@router.delete("/sessions/{session_id}/tasks/{job}")
async def cancel_task(session_id: UUID, job: UUID, request: Request, user: CurrentUser):
    return await request.app.state.sessions.jobs.cancel(user.id, str(session_id), str(job))


@router.delete("/sessions/{session_id}/tasks/{job}/list-entry", status_code=204, summary="从浮窗移除已结束任务")
async def hide_task(session_id: UUID, job: UUID, request: Request, user: CurrentUser) -> Response:
    await request.app.state.sessions.jobs.hide_from_list(user.id, str(session_id), str(job))
    return Response(status_code=204)


@router.delete("/sessions/{session_id}", status_code=204, summary="删除对话并停止生成")
async def delete_session(session_id: UUID, request: Request, user: CurrentUser) -> Response:
    await request.app.state.sessions.delete(session_id, user.id)
    return Response(status_code=204)


@router.get("/sessions/{session_id}/events", summary="订阅会话快照和回复增量", response_class=StreamingResponse)
async def session_events(session_id: UUID, request: Request, user: CurrentUser) -> StreamingResponse:
    sessions: Sessions = request.app.state.sessions
    if await sessions.store.owned_record(str(session_id), user.id) is None:
        raise HTTPException(status_code=404, detail="会话不存在。")
    events = authenticated_stream(request, sessions.events(session_id, user.id))
    return StreamingResponse(events, media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})
