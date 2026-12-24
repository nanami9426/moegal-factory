from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, Request, Response
from pydantic import BaseModel, StringConstraints

from ..auth.routes import CurrentUser
from ..environment import ExecutionEnvironment
from filesystem_service.contracts import DirectoryEntry, TextFile
from .store import Workspace

router = APIRouter(prefix="/workspaces", tags=["项目"])


class CreateWorkspace(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    execution_environment: ExecutionEnvironment | None = None


@router.get("")
async def list_workspaces(request: Request, user: CurrentUser) -> list[Workspace]:
    return await request.app.state.workspaces.list(user.id)


@router.post("", status_code=201)
async def create_workspace(body: CreateWorkspace, request: Request, user: CurrentUser,
                           idempotency_key: Annotated[UUID | None, Header()] = None) -> Workspace:
    return await request.app.state.workspaces.create(
        user.id, body.name, idempotency_key, execution_environment=body.execution_environment,
    )


@router.delete("/{workspace_id}", status_code=204, summary="永久删除项目及其聊天和文件")
async def remove_workspace(workspace_id: UUID, request: Request, user: CurrentUser) -> Response:
    await request.app.state.sessions.delete_workspace(workspace_id, user.id)
    return Response(status_code=204)


@router.get("/{workspace_id}/files")
async def list_directory(workspace_id: UUID, request: Request, user: CurrentUser, path: str = "") -> list[DirectoryEntry]:
    files = await request.app.state.workspaces.open(user.id, workspace_id)
    return await files.list_directory(path)


@router.get("/{workspace_id}/file")
async def read_file(workspace_id: UUID, path: str, request: Request, user: CurrentUser) -> TextFile:
    files = await request.app.state.workspaces.open(user.id, workspace_id)
    return await files.read_file(path)
