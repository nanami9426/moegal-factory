from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx

from filesystem_service.contracts import DirectoryEntry, FileVersion, Kind, TextFile, WorkspaceError, file_role
from ..environment import ExecutionEnvironment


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
    """

    client: httpx.AsyncClient | None
    owner: str
    workspace_id: UUID
    execution_environment: ExecutionEnvironment = "sandbox"
    kind: Kind = "project"
    register: Callable[[], Awaitable[None]] | None = None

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
            raise WorkspaceError(403, "普通聊天没有项目记忆。")

    async def request(self, method: str, suffix: str = "", **kwargs: Any) -> httpx.Response:
        if self.client is None:
            raise WorkspaceError(503, "当前执行环境的文件服务不可用。")
        resource = "workspaces" if self.kind == "project" else "sessions"
        url = f"/{resource}/{self.owner}/{self.workspace_id}{suffix}"
        try:
            response = await self.client.request(method, url, **kwargs)
        except httpx.RequestError:
            raise WorkspaceError(503, "暂时无法访问工作区。") from None
        if not response.is_success:
            if response.status_code in (403, 404, 409, 410, 413, 415, 422):
                raise WorkspaceError(response.status_code, str(response.json().get("detail", "文件操作失败。")))
            raise WorkspaceError(503, "暂时无法访问工作区。")
        return response

    async def list_directory(self, path: str = "") -> list[DirectoryEntry]:
        self.check_path(path)
        response = await self.request("GET", "/files", params={"path": path})
        return [DirectoryEntry.model_validate(item) for item in response.json()]

    async def read_file(self, path: str) -> TextFile:
        self.check_path(path)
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
        await self.prepare_session()
        response = await self.request("PUT", "/file", json={"path": path, "content": content,
                                                          "expected_version": expected_version})
        return FileVersion.model_validate(response.json())

    async def delete_memory_file(self, path: str, expected_version: str) -> None:
        if self.kind != "project" or file_role(path) != "memory":
            raise WorkspaceError(403, "只能删除项目 memory/ 下的记忆文件。")
        await self.request("DELETE", "/memory-file", params={"path": path, "expected_version": expected_version})
