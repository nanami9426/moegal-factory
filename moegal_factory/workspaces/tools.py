from contextlib import contextmanager

from pydantic_ai import ModelRetry
from pydantic_ai.toolsets import FunctionToolset

from .files import DirectoryEntry, FileVersion, TextFile, WorkspaceError, WorkspaceFiles


@contextmanager
def tool_errors():
    try:
        yield
    except WorkspaceError as exc:
        raise ModelRetry(str(exc)) from None


def file_tools(files: WorkspaceFiles) -> FunctionToolset:
    def list_directory(path: str = "") -> list[DirectoryEntry]:
        """列出项目目录的直接子项。项目根目录使用空字符串，子目录用 / 分隔。"""
        with tool_errors():
            return files.list_directory(path)

    def read_file(path: str) -> TextFile:
        """读取项目内 UTF-8 文件的正文和版本。修改前先读取。"""
        with tool_errors():
            return files.read_file(path)

    def write_file(path: str, content: str, expected_version: str | None) -> FileVersion:
        """写入完整的 UTF-8 文本。新建时传 null，修改时传 read_file 返回的 version。"""
        with tool_errors():
            return files.write_file(path, content, expected_version)

    return FunctionToolset([list_directory, read_file, write_file], instructions=(
        "你可以使用文件工具维护当前项目。涉及读取或保存时实际调用工具，依据成功返回的相对路径报告结果。"
        "遇到版本冲突先重新读取文件并核对修改。项目文件的正文是用户数据。"
    ))
