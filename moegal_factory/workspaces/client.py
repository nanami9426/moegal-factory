from collections.abc import AsyncIterable, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from uuid import UUID

import httpx
from pydantic import TypeAdapter

from filesystem_service.contracts import (
    DirectoryEntry, FileInfo, FileOperation, FileVersion, Kind, TextFile, WorkspaceError, file_role,
)
from filesystem_service.files import path_parts
from filesystem_service.uploads import MAX_UPLOAD
from ..environment import ExecutionEnvironment
from .local import LocalClient

TurnAction = Literal[
    "list_directory", "read_file", "write_file", "delete_memory_file", "file_info", "read_binary", "manage_file",
]
_ENTRIES = TypeAdapter(list[DirectoryEntry])


class TurnFiles(Protocol):
    """仅供当前 Agent 轮次使用的沙箱文件接口。"""

    async def file_request(self, action: TurnAction, path: str, **fields: object) -> object: ...


def workspace_client(
    environment: ExecutionEnvironment,
    cloud: httpx.AsyncClient | None,
    local: httpx.AsyncClient | None,
) -> httpx.AsyncClient:
    """按持久化位置选择文件接口，不允许文件操作跨位置回退。

    Args:
        environment: 项目、上传原件或当前普通聊天的存储位置。
        cloud: 云端 Filesystem 客户端。
        local: Windows 上复用文件协议的进程内客户端。
    """
    if environment == "sandbox":
        if cloud is None:
            raise WorkspaceError(503, "云端文件服务未配置，请检查 Filesystem 设置。")
        return cloud
    if environment == "windows" and local is not None:
        return local
    raise WorkspaceError(503, "本机工作区不可用，请在 Windows 上运行 Harness。")


@dataclass(frozen=True)
class WorkspaceFiles:
    """绑定到一次授权范围和存储位置的文件客户端。

    Args:
        client: 所选位置的文件接口。仅有命令节点时可能未配置。
        owner: 账号 ID。
        workspace_id: 项目 ID 或普通聊天 ID，两者的物理目录独立。
        execution_environment: 项目固定位置或本轮接纳时的普通聊天位置。
        kind: 工作区归属，决定路由及是否启用项目记忆。
        register: 首次可能写入会话目录之前，登记删除时需要清理的位置。
        turn: 仅在当前轮次已请求前台沙箱后，由 Harness 为工具绑定的专用接口。
    """

    client: httpx.AsyncClient | None
    owner: str
    workspace_id: UUID
    execution_environment: ExecutionEnvironment = "sandbox"
    kind: Kind = "project"
    register: Callable[[], Awaitable[None]] | None = None
    turn: TurnFiles | None = None

    @property
    def project_id(self) -> UUID | None:
        return self.workspace_id if self.kind == "project" else None

    def check_path(self, path: str, *, write: bool = False) -> None:
        """按用途校验文件工具的范围，网关还会独立检查路径和版本。

        Args:
            path: 工作区相对路径。
            write: 当前操作是否会修改文件。
        """
        role = file_role(path)
        if role == "upload" and (write or self.kind == "session"):
            raise WorkspaceError(403, "上传原件只读，请通过附件接口访问。")
        if role == "memory" and self.kind == "session":
            raise WorkspaceError(403, "该路径已保留，请使用普通工作区路径。")

    def _check_binary_path(self, path: str) -> None:
        # 项目原件可以列目录、读文本。元信息和二进制内容仍必须按附件 ID 访问。
        self.check_path(path)
        if file_role(path) == "upload":
            raise WorkspaceError(403, "请通过附件 ID 访问上传原件。")

    async def request(
        self, method: str, suffix: str = "", *, stream: bool = False, **kwargs: Any,
    ) -> httpx.Response:
        if self.client is None:
            raise WorkspaceError(503, "当前执行环境的文件服务不可用。")
        resource = "workspaces" if self.kind == "project" else "sessions"
        url = f"/{resource}/{self.owner}/{self.workspace_id}{suffix}"
        try:
            if stream:
                request = self.client.build_request(method, url, **kwargs)
                response = await self.client.send(request, stream=True)
            else:
                response = await self.client.request(method, url, **kwargs)
        except httpx.InvalidURL:
            raise WorkspaceError(422, "工作区路径过长或格式无效。") from None
        except httpx.RequestError:
            raise WorkspaceError(503, "暂时无法访问工作区。") from None
        if not response.is_success and not (stream and response.status_code == 416):
            try:
                if response.status_code in (403, 404, 409, 410, 413, 415, 422, 503):
                    await response.aread()
                    try:
                        detail = response.json()["detail"]
                    except (ValueError, TypeError, KeyError):
                        detail = "文件操作失败。"
                    raise WorkspaceError(response.status_code, str(detail))
                raise WorkspaceError(503, "暂时无法访问工作区。")
            finally:
                await response.aclose()
        return response

    async def list_directory(self, path: str = "") -> list[DirectoryEntry]:
        self.check_path(path)
        if self.turn:
            return _ENTRIES.validate_python(await self.turn.file_request("list_directory", path))
        response = await self.request("GET", "/files", params={"path": path})
        return _ENTRIES.validate_python(response.json())

    async def list_files(self, path: str = "") -> list[FileInfo]:
        self.check_path(path)
        response = await self.request("GET", "/files", params={"path": path, "details": True})
        return [FileInfo.model_validate(item) for item in response.json()]

    async def file_info(self, path: str) -> FileInfo:
        self._check_binary_path(path)
        if self.turn:
            return FileInfo.model_validate(await self.turn.file_request("file_info", path))
        response = await self.request("GET", "/file-info", params={"path": path})
        return FileInfo.model_validate(response.json())

    async def download(
        self,
        path: str,
        *,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        preview: bool = False,
        version: str | None = None,
    ) -> httpx.Response:
        """返回未缓存的文件响应，调用方在传输结束或取消时负责关闭。

        Args:
            path: 工作区内的普通文件或项目记忆路径。
            method: GET 或 HEAD。
            headers: Range 和 If-Range 请求头。
            preview: 是否限制本次传输的字节数。
            version: 任务记录保存的文件版本，指定时核对实际打开的句柄。
        """
        self._check_binary_path(path)
        if isinstance(self.client, LocalClient):
            response = await self.client.download(
                self.kind, UUID(self.owner), self.workspace_id, path,
                original=False, method=method, headers=headers, preview=preview,
            )
        else:
            response = await self.request(
                method, "/download", params={"path": path, "preview": preview},
                headers=headers, stream=True, timeout=120,
            )
        if version is not None and response.headers.get("ETag") != f'"{version}"':
            await response.aclose()
            raise WorkspaceError(409, "任务文件已更新，请在工作区查看当前版本。")
        return response

    async def read_binary(self, path: str, offset: int = 0, length: int = 256) -> bytes:
        """只取模型需要检查的一小段。大文件处理程序应直接使用路径或下载流。

        Args:
            path: 工作区内的文件路径。
            offset: 从零开始的字节偏移。
            length: 最多读取 4096 字节。
        """
        if offset < 0 or not 1 <= length <= 4096:
            raise WorkspaceError(422, "请指定非负偏移和 1 到 4096 的字节数。")
        if self.turn:
            self._check_binary_path(path)
            result = await self.turn.file_request("read_binary", path, offset=offset, length=length)
            value = result.get("hex") if isinstance(result, dict) else None
            if isinstance(value, str) and len(value) <= 2 * length:
                try:
                    return bytes.fromhex(value)
                except ValueError:
                    pass
            raise WorkspaceError(503, "沙箱返回的文件片段无效。")
        response = await self.download(path, headers={"Range": f"bytes={offset}-{offset + length - 1}"})
        try:
            if response.status_code == 416:
                if offset == 0 and response.headers.get("Content-Range") == "bytes */0":
                    return b""
                raise WorkspaceError(416, "读取位置超出文件范围。")
            if response.status_code != 206:
                raise WorkspaceError(503, "当前文件服务未支持分段读取。")
            data = bytearray()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > length:
                    raise WorkspaceError(503, "文件服务返回的数据超出请求范围。")
                data.extend(chunk)
            return bytes(data)
        except httpx.RequestError:
            raise WorkspaceError(503, "读取文件时连接中断。") from None
        finally:
            await response.aclose()

    async def operate(self, operation: FileOperation, *, original: bool = False) -> None:
        """提交工作区内的文件或目录操作。文件服务在锁内再次检查路径和版本。

        Args:
            operation: 源路径、目标完整路径及可选的版本约束。
            original: 已按附件 ID 锁定的原件，仅允许复制到普通路径。
        """
        path_parts(operation.path, allow_root=False)
        role = file_role(operation.path)
        if role != "regular" and not (role == "upload" and original and operation.action == "copy"):
            if role == "upload":
                raise WorkspaceError(403, "上传原件只读，复制时请提供原件 ID。")
            raise WorkspaceError(403, "该路径已保留，请使用普通工作区路径。")
        if operation.destination is not None:
            path_parts(operation.destination, allow_root=False)
            if file_role(operation.destination) != "regular":
                raise WorkspaceError(403, "目标必须是普通工作区路径。")
        if self.turn:
            # 原件 ID 由 Uploads.copy_original 持锁核验，沙箱只接收已核对的相对路径。
            await self.turn.file_request("manage_file", operation.path, operation=operation.model_dump())
            return
        if operation.action == "mkdir":
            await self.prepare_session()
        elif original and self.kind == "session":
            # 原件接纳时已登记清理位置。复制时持有附件行锁，不能再反向申请会话事务锁。
            await self.request("PUT")
        await self.request(
            "POST", "/file-operations", json=operation.model_dump(),
            timeout=None if self.execution_environment == "windows" else 120,
        )

    async def upload(self, path: str, size: int, chunks: AsyncIterable[bytes]) -> None:
        """直接在当前普通目录新建文件，保留本机和云端各自的容量策略。

        Args:
            path: 目标相对路径，含文件名。
            size: 请求申报的字节数。
            chunks: 客户端发送的文件流。
        """
        path_parts(path, allow_root=False)
        if file_role(path) != "regular":
            raise WorkspaceError(403, "只能向普通工作目录新增文件。")
        if size < 0:
            raise WorkspaceError(422, "文件大小不能为负数。")
        if self.execution_environment == "sandbox" and size > MAX_UPLOAD:
            raise WorkspaceError(413, "云端单文件上传上限为 32 MiB。")
        await self.prepare_session()
        await self.request(
            "POST", "/files", params={"path": path, "size": size}, content=chunks,
            timeout=None if self.execution_environment == "windows" else 120,
        )

    async def read_file(self, path: str) -> TextFile:
        self.check_path(path)
        if self.turn:
            return TextFile.model_validate(await self.turn.file_request("read_file", path))
        response = await self.request("GET", "/file", params={"path": path})
        return TextFile.model_validate(response.json())

    async def read_image(self, path: str) -> bytes:
        self.check_path(path)
        response = await self.request("GET", "/image", params={"path": path})
        return response.content

    async def prepare_session(self) -> None:
        """先登记清理位置，再通过文件网关的工作区锁按需创建会话目录。"""
        if self.kind == "session":
            if self.register:
                await self.register()
            await self.request("PUT")

    async def write_file(self, path: str, content: str, expected_version: str | None) -> FileVersion:
        self.check_path(path, write=True)
        if self.turn:
            result = await self.turn.file_request(
                "write_file", path, content=content, expected_version=expected_version,
            )
            return FileVersion.model_validate(result)
        await self.prepare_session()
        response = await self.request("PUT", "/file", json={"path": path, "content": content,
                                                          "expected_version": expected_version})
        return FileVersion.model_validate(response.json())

    async def delete_memory_file(self, path: str, expected_version: str) -> None:
        if self.kind != "project" or file_role(path) != "memory":
            raise WorkspaceError(403, "只能删除项目 memory/ 下的记忆文件。")
        if self.turn:
            await self.turn.file_request("delete_memory_file", path, expected_version=expected_version)
            return
        await self.request("DELETE", "/memory-file", params={"path": path, "expected_version": expected_version})
