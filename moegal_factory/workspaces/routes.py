from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, StringConstraints

from ..auth.routes import CurrentUser
from .files import DirectoryEntry, TextFile
from .store import Workspace

router = APIRouter(prefix="/workspaces", tags=["项目"])


class CreateWorkspace(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


@router.get("")
def list_workspaces(request: Request, user: CurrentUser) -> list[Workspace]:
    return request.app.state.workspaces.list(user.id)


@router.post("", status_code=201)
def create_workspace(body: CreateWorkspace, request: Request, user: CurrentUser) -> Workspace:
    return request.app.state.workspaces.create(user.id, body.name)


@router.delete("/{workspace_id}", status_code=204, summary="永久删除项目及其聊天和文件")
async def remove_workspace(workspace_id: UUID, request: Request, user: CurrentUser) -> Response:
    await request.app.state.sessions.delete_workspace(workspace_id, user.id)
    return Response(status_code=204)


@router.get("/{workspace_id}/files")
def list_directory(workspace_id: UUID, request: Request, user: CurrentUser, path: str = "") -> list[DirectoryEntry]:
    return request.app.state.workspaces.open(user.id, workspace_id).list_directory(path)


@router.get("/{workspace_id}/file")
def read_file(workspace_id: UUID, path: str, request: Request, user: CurrentUser) -> TextFile:
    return request.app.state.workspaces.open(user.id, workspace_id).read_file(path)
