"""任务输入和输出只引用工作区文件。大文件由程序在工作目录中直接读写。"""

from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from filesystem_service.contracts import WorkspaceError
from filesystem_service.disk_operations import ordinary_parts
from .client import WorkspaceFiles
from .local import LocalClient
from .uploads import Uploads, UploadScope


class TaskInput(BaseModel):
    """支持附件 ID、普通路径，或直接复用上一步返回的文件引用。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    path: str | None = None
    upload_id: str | None = None
    version: str | None = None
    role: str | None = Field(default=None, min_length=1, max_length=64)
    # 兼容完整的历史文件引用。实际大小和类型始终重新读取。
    size: int | None = None
    media_type: str | None = None


class TaskOutput(BaseModel):
    """程序只声明相对路径和可选用途，不能自行指定版本、大小或归属。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    path: str
    role: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[^\x00-\x1f]+$")


async def regular_file(files: WorkspaceFiles, path: str) -> dict[str, JsonValue]:
    """用文件网关检查实际文件、链接和 Windows 短名称，不读取正文。"""
    ordinary_parts(path)
    info = await files.file_info(path)
    if info.kind != "file" or info.role != "regular" or info.path != path:
        raise WorkspaceError(409, "任务引用必须指向普通工作文件。")
    return {"path": path, "size": info.size, "version": info.version, "media_type": info.media_type}


async def _input(
    files: WorkspaceFiles,
    uploads: Uploads,
    item: TaskInput,
) -> dict[str, JsonValue]:
    """按原件 ID 或普通文件路径解析输入，排队期间被替换的版本不能继续使用。"""
    if item.upload_id is not None:
        scope = UploadScope(files.owner, files.kind, str(files.workspace_id), files.execution_environment)
        name, response = await uploads.resource(scope, UUID(item.upload_id), "file", method="HEAD")
        try:
            path = f"user_upload/{name}"
            if item.path is not None and item.path != path:
                raise WorkspaceError(409, "上传原件与输入路径不一致。")
            ref: dict[str, JsonValue] = {
                "path": path, "size": int(response.headers["Content-Length"]),
                "version": response.headers["ETag"].strip('"'), "media_type": response.headers["Content-Type"],
            }
        finally:
            await response.aclose()
    else:
        ref = await regular_file(files, item.path or "")
    if item.version is not None and ref["version"] != item.version:
        raise WorkspaceError(409, "任务输入文件已更新，请核对当前版本。")
    if item.role:
        ref["role"] = item.role
    return ref


class WorkspaceTask(BaseModel):
    """由专用工具构造的文件任务，程序侧的工作区和任务编号由 Harness 补齐。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    inputs: list[TaskInput] = Field(max_length=64)
    output_directory: str
    parameters: dict[str, Any]

    async def prepare(self, files: WorkspaceFiles, uploads: Uploads, job_id: str) -> dict[str, Any]:
        """启动时才解析实际路径，避免排队或重启后沿用旧授权。

        Args:
            files: 与当前程序工作目录绑定的工作区。
            uploads: 原件的归属验证和文件服务。
            job_id: 调度器分配的稳定编号。
        """
        inputs = [await _input(files, uploads, item) for item in self.inputs]
        if self.output_directory:
            if not isinstance(files.client, LocalClient):
                raise WorkspaceError(409, "本机任务无法访问此工作区。")
            await files.client.directory(files.kind, UUID(files.owner), files.workspace_id, self.output_directory)
        return {
            "job_id": job_id,
            "workspace": {"kind": files.kind, "environment": files.execution_environment},
            "inputs": inputs,
            "output_directory": self.output_directory,
            "parameters": self.parameters,
        }
