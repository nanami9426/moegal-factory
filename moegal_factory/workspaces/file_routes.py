"""普通聊天与项目的文件面板共用同一组接口。"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response

from filesystem_service.contracts import DirectoryEntry, FileInfo, FileOperation, TextFile, WorkspaceError
from ..auth.routes import CurrentUser
from ..environment import ExecutionEnvironment
from .client import WorkspaceFiles
from .transfer import download_headers, relay_download
from .upload_routes import image_preview
from .uploads import read_image_bytes

router = APIRouter(tags=["工作区文件"])


class ChangeRequest(FileOperation):
    """复制上传原件时必须额外提供附件 ID，普通文件只用工作区相对路径。"""

    upload_id: UUID | None = None


def bind(resource: str) -> None:
    """按资源绑定同一组授权、预览、下载和管理接口。

    Args:
        resource: workspaces 使用固定项目位置，sessions 按会话绑定确定实际位置。
    """
    base = f"/{resource}/{{key}}"

    async def resolve(
        key: UUID, request: Request, user: CurrentUser,
        execution_environment: ExecutionEnvironment | None = None,
    ) -> WorkspaceFiles:
        if resource == "sessions":
            return await request.app.state.sessions.workspace_for_session(user.id, key, execution_environment)
        files = await request.app.state.workspaces.open(user.id, key)
        if execution_environment and execution_environment != files.execution_environment:
            raise WorkspaceError(409, "项目位置与当前页面不一致，请刷新。")
        return files

    Files = Annotated[WorkspaceFiles, Depends(resolve)]

    @router.get(base + "/files", summary="列出目录，可附带大小、版本与权限")
    async def listing(files: Files, path: str = "", details: bool = False) -> list[FileInfo] | list[DirectoryEntry]:
        return await files.list_files(path) if details else await files.list_directory(path)

    @router.get(base + "/file", summary="读取 UTF-8 文本及编辑版本")
    async def read(files: Files, path: str) -> TextFile:
        return await files.read_file(path)

    @router.get(base + "/file-info", summary="查询文件或目录信息")
    async def info(files: Files, path: str) -> FileInfo:
        return await files.file_info(path)

    @router.get(base + "/image", summary="预览工作区图片")
    async def image(files: Files, path: str, version: str | None = None) -> Response:
        if version is not None:
            source = await files.download(path, preview=True, version=version)
            return await image_preview(await read_image_bytes(source), full=True)
        return await image_preview(await files.read_image(path), full=True)

    @router.head(base + "/download", summary="查询下载响应头")
    @router.get(base + "/download", summary="下载工作区文件，支持单段 Range")
    async def download(
        files: Files,
        path: str,
        request: Request,
        preview: bool = False,
        version: str | None = None,
    ) -> Response:
        response = await files.download(
            path, method=request.method, headers=download_headers(request), preview=preview, version=version,
        )
        return relay_download(response, path.rsplit("/", 1)[-1])

    @router.post(base + "/files", status_code=201, summary="上传普通工作文件，不覆盖同名文件")
    async def upload(files: Files, path: str, size: int, request: Request) -> Response:
        await files.upload(path, size, request.stream())
        return Response(status_code=201)

    @router.post(base + "/file-operations", status_code=204, summary="新建目录、改名、移动、复制或删除")
    async def change(files: Files, body: ChangeRequest, request: Request) -> Response:
        operation = FileOperation.model_validate(body.model_dump(exclude={"upload_id"}))
        if body.upload_id is not None:
            await request.app.state.sessions.uploads.copy_original(files, body.upload_id, operation)
        else:
            await files.operate(operation)
        return Response(status_code=204)


bind("workspaces")
bind("sessions")
