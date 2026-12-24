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
from ..environment import ExecutionEnvironment, selected_environment
from .uploads import UploadRef, UploadScope

router = APIRouter(tags=["上传文件"])


@router.post("/uploads/drafts", status_code=201)
async def draft(
    name: str,
    size: int,
    request: Request,
    user: CurrentUser,
    workspace_id: UUID | None = None,
    execution_environment: ExecutionEnvironment | None = None,
    idempotency_key: UUID | None = Header(None),
) -> UploadRef:
    """为输入框暂存附件。草稿发送前不占用项目上传区的配额。

    Args:
        name: 原始文件名。
        size: 文件字节数。
        request: 提供账号服务和上传流。
        user: 已登录用户。
        workspace_id: 所选项目 ID，普通聊天省略以使用账号偏好。
        execution_environment: 可选的预期位置，防止另一标签页切换位置后传错文件。
        idempotency_key: 同一次上传重试时复用的编号。
    """
    sessions = request.app.state.sessions
    project = await sessions.workspaces.open(user.id, workspace_id) if workspace_id else None
    return await sessions.uploads.stage(
        user.id, name, size, request.stream(), request_key=idempotency_key,
        environment=project.execution_environment if project else None,
        expected_environment=execution_environment,
    )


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


async def scope_for(resource: str, key: UUID, request: Request, owner: str) -> UploadScope:
    """按会话的真实项目归属决定目录，普通聊天沿用当前账号偏好。

    Args:
        resource: 路径中的 workspaces 或 sessions。
        key: 对应资源的 ID。
        request: 提供项目和会话服务。
        owner: 已鉴权账号。
    """
    sessions = request.app.state.sessions
    if resource == "workspaces":
        project = key
    elif resource == "sessions":
        record = await sessions.store.owned_record(str(key), owner)
        if not record:
            raise WorkspaceError(404, "上传目录不存在。")
        project = bound_workspace(record)
        if not project:
            environment = await selected_environment(sessions.uploads.pool, owner)
            return UploadScope(owner, "session", str(key), environment)
    else:
        raise WorkspaceError(404, "上传目录不存在。")
    files = await sessions.workspaces.open(owner, project)
    return UploadScope(owner, "project", str(project), files.execution_environment)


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
async def upload(
    resource: str,
    key: UUID,
    name: str,
    size: int,
    request: Request,
    user: CurrentUser,
    execution_environment: ExecutionEnvironment | None = None,
    idempotency_key: UUID | None = Header(None),
) -> UploadRef:
    """将文件直接发布到账号有权访问的会话或项目。

    Args:
        resource: workspaces 或 sessions。
        key: 项目或聊天 ID。
        name: 原始文件名。
        size: 文件字节数。
        request: 提供会话服务和上传流。
        user: 已登录账号。
        execution_environment: 可选的预期位置，与实际目录不符时拒绝上传。
        idempotency_key: 同一次上传重试时复用的编号。
    """
    scope = await scope_for(resource, key, request, user.id)
    uploads = request.app.state.sessions.uploads
    ref = await uploads.stage(
        user.id, name, size, request.stream(), request_key=idempotency_key, scope=scope,
        expected_environment=execution_environment,
    )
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
    name, response = await request.app.state.sessions.uploads.resource(scope, item, "file", include_history=True)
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
