from dataclasses import dataclass
from uuid import UUID

import httpx

from filesystem_service.contracts import DirectoryEntry, FileVersion, TextFile, WorkspaceError


@dataclass(frozen=True)
class WorkspaceFiles:
    client: httpx.AsyncClient
    owner: str
    workspace_id: UUID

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
