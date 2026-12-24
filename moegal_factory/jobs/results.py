"""统一任务结果。声明的项目文件经文件网关保存，只有引用进入任务快照。"""

import math
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

from filesystem_service.contracts import FileVersion, WorkspaceError
from filesystem_service.files import MAX_TEXT_BYTES, path_parts

from ..environment import ExecutionEnvironment
from ..workspaces.client import WorkspaceFiles
from ..workspaces.store import Workspaces


class TextArtifact(BaseModel):
    """执行器显式返回的项目文本产物。目录和项目归属由调度器确定。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    name: str
    content: str

    @field_validator("name")
    @classmethod
    def file_name(cls, value: str) -> str:
        try:
            if len(path_parts(value, allow_root=False)) != 1 or len(value.encode()) > 255:
                raise ValueError("产物必须使用单个文件名。")
        except WorkspaceError as exc:
            raise ValueError("产物文件名无效。") from exc
        return value

    @field_validator("content")
    @classmethod
    def text_content(cls, value: str) -> str:
        if "\x00" in value or len(value.encode()) > MAX_TEXT_BYTES:
            raise ValueError("产物超出项目文本文件限制。")
        return value


def _check_json(value: JsonValue) -> None:
    """在回执进入 PostgreSQL 的 JSONB 列前排除空字符和非有限数值。"""
    if isinstance(value, dict):
        for key, item in value.items():
            _check_json(key)
            _check_json(item)
    elif isinstance(value, list):
        for item in value:
            _check_json(item)
    elif isinstance(value, str) and "\x00" in value:
        raise ValueError("任务结果包含空字符。")
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError("任务结果包含无效数值。")


class TaskResult(BaseModel):
    """所有执行器共用的结果字段，产物正文只在交接时存在。"""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    result: dict[str, JsonValue] | None
    artifacts: list[TextArtifact] = Field(default_factory=list, max_length=16)

    @field_validator("result")
    @classmethod
    def check_result(cls, result: dict[str, JsonValue] | None) -> dict[str, JsonValue] | None:
        _check_json(result)
        return result

    @field_validator("artifacts")
    @classmethod
    def unique_names(cls, items: list[TextArtifact]) -> list[TextArtifact]:
        if len({item.name.casefold() for item in items}) != len(items):
            raise ValueError("任务产物文件名重复。")
        return items


async def _create(files: WorkspaceFiles, path: str, content: str) -> FileVersion:
    """重试时仅复用内容相同的文件，永不覆盖项目中已有的修改。"""
    try:
        return await files.write_file(path, content, expected_version=None)
    except WorkspaceError as exc:
        if exc.status != 409:
            raise
        saved = await files.read_file(path)
        if saved.content != content:
            raise
        return FileVersion(path=saved.path, version=saved.version)


async def publish(
    workspaces: Workspaces | None,
    owner: str,
    project: str | None,
    job_id: str,
    output: TaskResult,
    *,
    environment: ExecutionEnvironment | None = None,
) -> dict[str, JsonValue]:
    """把显式产物写到原项目，并生成面板与 Agent 共同读取的结果。

    Args:
        workspaces: Harness 的项目服务。
        owner: 持久化的任务所有者。
        project: 提交时已绑定的项目。
        job_id: 服务端生成的任务编号，同时用作产物子目录。
        output: 执行器已返回的结构化数据和文件。
        environment: 任务实际执行位置，拒绝把升级前的异地产物写入当前项目。
    """
    result = dict(output.result or {})
    references: list[JsonValue] = []
    try:
        if not workspaces or not project:
            raise WorkspaceError(403, "任务没有绑定项目。")
        files = await workspaces.open(owner, UUID(project))
        if environment and files.execution_environment != environment:
            raise WorkspaceError(409, "产物与项目的存储位置不同。")
        for artifact in output.artifacts:
            path = f"artifacts/{UUID(job_id)}/{artifact.name}"
            saved = await _create(files, path, artifact.content)
            references.append(saved.model_dump())
    except (WorkspaceError, ValueError):
        result["artifact_error"] = "部分或全部产物未能确认写入，请检查项目权限、文件冲突和空间。"
    result["artifacts"] = references
    return result
