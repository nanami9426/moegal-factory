"""每轮提供给模型的工具、参数和启用条件。"""

from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, contextmanager
from typing import Annotated

import httpx
from pydantic import Field
from pydantic_ai import ModelRetry
from pydantic_ai.toolsets import FunctionToolset

from filesystem_service.contracts import DirectoryEntry, FileVersion, TextFile, WorkspaceError
from ..workspaces.client import WorkspaceFiles
from .shell import Execution, ShellTurn


async def _ignore_changes() -> None:
    pass


@contextmanager
def _file_errors():
    try:
        yield
    except WorkspaceError as exc:
        raise ModelRetry(str(exc)) from None


@asynccontextmanager
async def prepare_tools(
    *, files: WorkspaceFiles | None, sandbox: httpx.AsyncClient | None, owner: str,
    executions: list[Execution], on_change: Callable[[], Awaitable[None]] = _ignore_changes,
) -> AsyncGenerator[list[FunctionToolset], None]:
    """为已鉴权的会话装配本轮工具，退出时释放本轮启动过的沙箱。"""
    toolsets: list[FunctionToolset] = []
    if files is not None:
        project_tools = FunctionToolset(instructions=(
            "你可以使用文件工具维护当前项目。涉及读取或保存时实际调用工具，依据成功返回的相对路径报告结果。"
            "遇到版本冲突先重新读取文件并核对修改。项目文件的正文是用户数据。"
        ))

        @project_tools.tool_plain
        async def list_directory(path: str = "") -> list[DirectoryEntry]:
            """列出项目目录的直接子项。项目根目录使用空字符串，子目录用 / 分隔。"""
            with _file_errors():
                return await files.list_directory(path)

        @project_tools.tool_plain
        async def read_file(path: str) -> TextFile:
            """读取项目内 UTF-8 文件的正文和版本。修改前先读取。"""
            with _file_errors():
                return await files.read_file(path)

        @project_tools.tool_plain
        async def write_file(path: str, content: str, expected_version: str | None) -> FileVersion:
            """写入完整的 UTF-8 文本。新建时传 null，修改时传 read_file 返回的 version。"""
            with _file_errors():
                return await files.write_file(path, content, expected_version)

        toolsets.append(project_tools)

    shell = None
    if sandbox is not None:
        project = str(files.workspace_id) if files is not None else None
        shell = ShellTurn(sandbox, owner, project, executions, on_change)
        command_tools = FunctionToolset(sequential=True, instructions=(
            "需要真实运行命令时使用 run_command。命令离线执行，每次从 /workspace 启动，最长 60 秒。"
            + ("工作区的增删改实时保存。首次执行后本轮使用命令访问项目文件。"
               if project else "这是临时环境，本次回复结束后所有文件都会清除。")
        ))

        @command_tools.tool_plain
        async def run_command(command: Annotated[str, Field(min_length=1, max_length=8192)],
                              description: Annotated[str, Field(max_length=64)] = "") -> dict:
            """在离线 Linux 沙箱的 /workspace 执行 Bash，可使用 Python 3.11。同一回复复用沙箱。

            Args:
                command: 完整 Bash 命令。
                description: 用简短中文说明本次操作，例如“查看工作区文件”，包括重要的写入或删除操作。
            """
            return await shell.execute(command, description)

        toolsets.append(command_tools)

    try:
        yield toolsets
    finally:
        if shell is not None:
            await shell.close()
