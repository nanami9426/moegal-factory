"""本机工作区通过进程内文件服务读写。下载直接消费受检句柄，避免 ASGITransport 整包缓冲。"""

import secrets
import stat
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

import httpx
from anyio import to_thread

from filesystem_service.app import create_app
from filesystem_service.binary import open_binary, prepare_download, read_chunks
from filesystem_service.contracts import Kind, WorkspaceError
from filesystem_service.disk import file_errors, file_role, file_version, path_parts, safe_stat
from filesystem_service.disk_operations import ordinary_parts
from filesystem_service.files import WorkspaceFiles
from filesystem_service.local import LocalStorage
from filesystem_service.uploads import open_local_upload


class _FileStream(httpx.AsyncByteStream):
    """从已定位的文件句柄分块读取，支持提前结束下载。

    Args:
        stream: 已通过文件服务路径检查的只读文件句柄。
        length: 此次响应的实际字节数，范围请求可能只读文件的一部分。
    """

    def __init__(self, stream: BinaryIO, length: int) -> None:
        self._stream = stream
        self.length = length

    async def __aiter__(self) -> AsyncIterator[bytes]:
        if not self.length:
            return
        try:
            async for data in read_chunks(self._stream, self.length):
                yield data
        except OSError as error:
            raise httpx.ReadError("本机文件传输中断。") from error
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        self._stream.close()


class LocalClient(httpx.AsyncClient):
    """本机文件适配器与进程内的网关共用工作区锁和文件校验。

    Args:
        root: 与本机文件服务共享的存储根目录。
        transport: 连接该服务实例的 ASGI 传输层。
        token: 进程内请求的随机凭证。
        workspace: 本机文件服务创建工作区对象的工厂。
    """

    def __init__(
        self,
        root: Path,
        transport: httpx.ASGITransport,
        token: str,
        workspace: Callable[[UUID, UUID, Kind], WorkspaceFiles],
    ) -> None:
        super().__init__(
            transport=transport,
            base_url="http://workspace.local",
            headers={"Authorization": f"Bearer {token}"},
            trust_env=False,
        )
        self._storage = LocalStorage(root)
        self._workspace = workspace

    async def directory(self, kind: Kind, owner: UUID, scope: UUID, output: str = "") -> Path:
        """用文件服务的工作区锁检查本机目录及删除标记。

        Args:
            kind: 工作区类型。
            owner: 已核对的账号编号。
            scope: 已核对的项目或普通聊天编号。
            output: 指定时仅在普通目录下按需创建任务输出目录。
        """
        def resolve() -> Path:
            files = self._workspace(owner, scope, kind)
            parts = ordinary_parts(output) if output else []
            with files.locked(), file_errors(), files.target(parts, make_parents=bool(parts)) as path:
                if parts:
                    path.mkdir(exist_ok=True)
                    if not stat.S_ISDIR(safe_stat(path).st_mode):
                        raise WorkspaceError(409, "任务输出路径必须是目录。")
                return path

        return await to_thread.run_sync(resolve)

    async def native_path(
        self,
        kind: Kind,
        owner: UUID,
        scope: UUID,
        path: str,
        *,
        directory: bool,
        version: str | None,
        upload: bool = False,
    ) -> Path:
        """定位现有对象，沿用工作区锁、删除标记、链接检查和版本规则。查询不会创建目录。

        Args:
            kind: 项目或普通会话。
            owner: 已认证的本机账号。
            scope: 已核对归属的工作区编号。
            path: 工作区相对路径，原件使用数据库中记录的文件名。
            directory: 预期目标是否为目录。
            version: 文件列表中的版本、任务完成时的版本或原件句柄的 ETag。
            upload: 仅限已按附件 ID 核实的原件。
        """
        def resolve() -> Path:
            files = self._workspace(owner, scope, kind)
            parts = path_parts(path, allow_root=directory)
            originals = file_role(path) == "upload"
            if upload and (directory or len(parts) != 1):
                raise WorkspaceError(422, "上传原件名称无效。")
            if not upload and originals and not (directory and len(parts) == 1):
                raise WorkspaceError(403, "请使用附件编号访问上传原件。")
            with files.locked(), file_errors(), files.target([] if upload or originals else parts) as target:
                if upload or originals:
                    target = target / "user_upload"
                    if not stat.S_ISDIR(safe_stat(target).st_mode):
                        raise WorkspaceError(409, "上传目录已经变化。")
                    if upload:
                        target /= path
                info = safe_stat(target)
                if stat.S_ISDIR(info.st_mode) != directory:
                    raise WorkspaceError(409, "目标类型已更改，请刷新文件面板。")
                if version and version != file_version(info):
                    raise WorkspaceError(409, "文件已更新，请刷新文件面板。")
                return target

        return await to_thread.run_sync(resolve)

    async def download(
        self,
        kind: Kind,
        owner: UUID,
        scope: UUID,
        name: str,
        *,
        original: bool = True,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        preview: bool = False,
    ) -> httpx.Response:
        """通过文件服务的句柄与范围检查构造本机分块响应。

        Args:
            kind: 已鉴权的普通聊天或项目。
            owner: 账号编号。
            scope: 会话或项目编号。
            name: 上传记录的名称或工作区相对路径。
            original: 是否通过已鉴权的附件 ID 读取原件。
            method: GET 或仅查询元数据的 HEAD。
            headers: 请求的字节范围和续传条件。
            preview: 是否限制预览响应大小。
        """
        def open_file() -> BinaryIO:
            if original:
                return open_local_upload(self._storage, kind, owner, scope, name)
            return open_binary(self._workspace(owner, scope, kind), name)

        file = await to_thread.run_sync(open_file)
        try:
            request = self.build_request(method, "/download", headers=headers)
            result = prepare_download(file, name, request.headers, method=method, preview=preview)
            if not result.length:
                file.close()
            return httpx.Response(
                result.status_code, request=request, headers=result.headers,
                stream=_FileStream(file, result.length),
            )
        except BaseException:
            file.close()
            raise


@asynccontextmanager
async def local_client(root: Path) -> AsyncIterator[LocalClient]:
    """让文件工具和上传服务通过现有接口访问本机文件。

    Args:
        root: 本机工作目录的根路径，须与 Windows 命令执行器使用同一配置。

    Yields:
        使用进程内文件服务的客户端，不发出网络请求。
    """
    token = secrets.token_urlsafe()
    service = create_app(root, token, local=True)
    async with service.router.lifespan_context(service), LocalClient(
        root, httpx.ASGITransport(app=service), token, service.state.workspace,
    ) as client:
        yield client
