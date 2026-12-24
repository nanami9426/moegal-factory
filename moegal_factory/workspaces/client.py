from dataclasses import dataclass
from uuid import UUID

import httpx

from filesystem_service.contracts import DirectoryEntry, FileVersion, TextFile, WorkspaceError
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
    client: httpx.AsyncClient
    owner: str
    workspace_id: UUID
    execution_environment: ExecutionEnvironment = "sandbox"

    async def request(self, method: str, suffix: str = "", **kwargs):
        url = f"/workspaces/{self.owner}/{self.workspace_id}{suffix}"
        try:
            response = await self.client.request(method, url, **kwargs)
        except httpx.RequestError:
            raise WorkspaceError(503, "暂时无法访问项目文件。") from None
        if not response.is_success:
            if response.status_code in (403, 404, 409, 410, 413, 415, 422):
                raise WorkspaceError(response.status_code, str(response.json().get("detail", "文件操作失败。")))
            raise WorkspaceError(503, "暂时无法访问项目文件。")
        return response

    async def list_directory(self, path: str = "") -> list[DirectoryEntry]:
        response = await self.request("GET", "/files", params={"path": path})
        return [DirectoryEntry.model_validate(item) for item in response.json()]

    async def read_file(self, path: str) -> TextFile:
        response = await self.request("GET", "/file", params={"path": path})
        return TextFile.model_validate(response.json())

    async def read_image(self, path: str) -> bytes:
        response = await self.request("GET", "/image", params={"path": path})
        return response.content

    async def write_file(self, path: str, content: str, expected_version: str | None) -> FileVersion:
        response = await self.request("PUT", "/file", json={"path": path, "content": content,
                                                          "expected_version": expected_version})
        return FileVersion.model_validate(response.json())

    async def delete_memory_file(self, path: str, expected_version: str) -> None:
        await self.request("DELETE", "/memory-file", params={"path": path, "expected_version": expected_version})
