import asyncio
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Header, Request, Response
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

from filesystem_service.contracts import WorkspaceError
from filesystem_service.images import normalize_image
from ..auth.routes import CurrentUser
from ..chat.workspace import bound_workspace
from .uploads import UploadScope

router = APIRouter(tags=["上传文件"])


@router.post("/uploads/drafts", status_code=201)
async def draft(name: str, size: int, request: Request, user: CurrentUser, idempotency_key: UUID | None = Header(None)):
    return await request.app.state.sessions.uploads.stage(user.id, name, size, request.stream(), request_key=idempotency_key)


@router.delete("/uploads/drafts/{item}", status_code=204)
async def discard(item: UUID, request: Request, user: CurrentUser):
    await request.app.state.sessions.uploads.delete(user.id, item)
    return Response(status_code=204)


async def image_preview(data: bytes, full: bool = False) -> Response:
    content, mime, _, _ = await asyncio.to_thread(normalize_image, data, edge=2048 if full else 320,
                                                   preview=True)
    return Response(content, media_type=mime, headers={"Cache-Control": "private, no-store",
                                                        "X-Content-Type-Options": "nosniff"})


@router.get("/uploads/drafts/{item}/preview")
async def draft_preview(item: UUID, request: Request, user: CurrentUser, full: bool = False):
    data = await request.app.state.sessions.uploads.draft_bytes(user.id, item)
    return await image_preview(data, full)


async def scope_for(resource: str, key: UUID, request, owner):
    sessions = request.app.state.sessions
    if resource == "workspaces":
        await sessions.workspaces.open(owner, key)
        return UploadScope(owner, "project", str(key))
    if resource == "sessions":
        record = await sessions.store.owned_record(str(key), owner)
        if record:
            project = bound_workspace(record)
            if project:
                await sessions.workspaces.open(owner, project)
            return UploadScope(owner, "project" if project else "session", str(project or key))
    raise WorkspaceError(404, "上传目录不存在。")


base = "/{resource}/{key}/uploads"


@router.get(base + "/{item}/preview")
async def preview(resource: str, key: UUID, item: UUID, request: Request, user: CurrentUser, full: bool = False):
    scope = await scope_for(resource, key, request, user.id)
    _, data = await request.app.state.sessions.uploads.image_bytes(scope, item)
    return await image_preview(data, full)


@router.get(base)
async def listing(resource: str, key: UUID, request: Request, user: CurrentUser):
    scope = await scope_for(resource, key, request, user.id)
    return await request.app.state.sessions.uploads.list(scope)


@router.post(base, status_code=201)
async def upload(resource: str, key: UUID, name: str, size: int, request: Request, user: CurrentUser,
                 idempotency_key: UUID | None = Header(None)):
    scope = await scope_for(resource, key, request, user.id)
    uploads = request.app.state.sessions.uploads
    ref = await uploads.stage(user.id, name, size, request.stream(), request_key=idempotency_key, scope=scope)
    try:
        async with uploads.admission(scope, [ref.id]) as (refs, _):
            result, = refs
    except BaseException:
        await uploads.pool.execute("UPDATE moegal_uploads SET state='deleting' WHERE id=$1 AND state='draft' AND kind IS NULL", ref.id)
        raise
    # 归属一旦提交，网关中断后仍可用同一上传请求恢复原件。
    await uploads.sync(result.id)
    return result


@router.get(base + "/{item}")
async def download(resource: str, key: UUID, item: UUID, request: Request, user: CurrentUser):
    scope = await scope_for(resource, key, request, user.id)
    name, response = await request.app.state.sessions.uploads.resource(scope, item, "file")
    return StreamingResponse(response.aiter_bytes(), media_type="application/octet-stream",
                             headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(name, safe=""),
                                      "X-Content-Type-Options": "nosniff"},
                             background=BackgroundTask(response.aclose))


@router.delete(base + "/{item}", status_code=204)
async def remove(resource: str, key: UUID, item: UUID, request: Request, user: CurrentUser):
    scope = await scope_for(resource, key, request, user.id)
    await request.app.state.sessions.uploads.delete(user.id, item, scope)
    sessions = request.app.state.sessions
    if scope.kind == "project":
        for session in await sessions.store.workspace_session_ids(user.id, UUID(scope.key)):
            sessions._notify(session)
    else:
        sessions._notify(str(key))
    return Response(status_code=204)
