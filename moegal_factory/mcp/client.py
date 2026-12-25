"""MCP 的连接生命周期和后台调用。本机目录始终从授权工作区取得。"""

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from fastmcp.client.logging import LogMessage
from fastmcp.client.transports import StdioTransport, StreamableHttpTransport
from pydantic_ai.mcp import MCPToolset, ProcessToolCallback

from filesystem_service.contracts import WorkspaceError
from ..jobs.executors import JobRequest
from ..jobs.results import TaskResult
from ..workspaces.uploads import Uploads
from .config import MCPServerConfig
from .results import background_result, check_size

Progress = Callable[[float, float | None, str | None], None]
Log = Callable[[str, str], None]
logger = logging.getLogger(__name__)


@asynccontextmanager
async def connected(
    server: str,
    config: MCPServerConfig,
    cwd: Path | None,
    *,
    process_tool_call: ProcessToolCallback | None = None,
    on_progress: Progress | None = None,
    on_log: Log | None = None,
) -> AsyncIterator[MCPToolset]:
    """建立独立的 MCP 会话，关闭连接后清理临时目录。

    Args:
        server: 服务的稳定配置名。
        config: 此服务的连接和超时设置。
        cwd: 本机调用的工作区根目录，HTTP 服务不接收本机路径。
        process_tool_call: Agent 轮次使用的工具分流回调。
        on_progress: 后台任务的进度接收器。
        on_log: 后台任务的日志接收器。
    """
    async def progress(value: float, total: float | None, message: str | None) -> None:
        if on_progress:
            on_progress(value, total, message)

    async def log(event: LogMessage) -> None:
        if not on_log:
            return
        data = event.data
        if isinstance(data, dict) and "msg" in data:
            data = data["msg"]
        text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
        stream = "stdout" if event.level in {"debug", "info", "notice"} else "stderr"
        on_log(stream, text.rstrip() + "\n")

    if not config.enabled:
        raise ValueError("MCP 服务已停用。")
    async with AsyncExitStack() as stack:
        if config.transport == "stdio":
            if config.environment != "windows" or cwd is None:
                raise WorkspaceError(403, "本机 MCP 服务需要 Windows 工作区。")
            if not Path(config.command).is_file():
                raise FileNotFoundError
            scratch = stack.enter_context(TemporaryDirectory(prefix="moegal-mcp-"))
            transport = StdioTransport(
                command=config.command, args=list(config.args), cwd=str(cwd), keep_alive=False,
                env={"TEMP": scratch, "TMP": scratch, "TMPDIR": scratch, "PYTHONUTF8": "1"},
                log_file=Path(os.devnull),
            )
        else:
            token = config.token.get_secret_value()
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            transport = StreamableHttpTransport(url=config.url, headers=headers)
        tools = MCPToolset(
            transport, id=f"mcp.{server}", process_tool_call=process_tool_call,
            tool_error_behavior="error", prefer_tasks=False, log_handler=log,
            progress_handler=progress if on_progress else None,
            init_timeout=config.connect_timeout_seconds, read_timeout=config.timeout_seconds,
        )
        connection = AsyncExitStack()
        try:
            async with asyncio.timeout(config.connect_timeout_seconds):
                await connection.enter_async_context(tools)
            yield tools
        finally:
            # 断网后 SDK 关闭 HTTP 会话时还可能报错。只处理清理异常，不覆盖调用结果或取消信号。
            try:
                await connection.aclose()
            except Exception as exc:
                logger.warning("关闭 MCP 服务 %s 连接失败 (%s)", server, type(exc).__name__)


async def call_background(
    server: str,
    config: MCPServerConfig,
    cwd: Path | None,
    tool: str,
    arguments: dict[str, Any],
    on_progress: Progress,
    on_log: Log,
) -> TaskResult:
    """通过独立连接调用工具，保留同时带有媒体的结构化结果。

    Args:
        server: 稳定的服务名。
        config: 服务连接和工具映射。
        cwd: 本机工作目录，HTTP 调用传入 None。
        tool: MCP 服务上的原始工具名。
        arguments: 已解析的命名参数。
        on_progress: 任务进度接收器。
        on_log: 任务日志接收器。
    """
    async with connected(server, config, cwd, on_progress=on_progress, on_log=on_log) as tools:
        reply = await tools.client.call_tool(tool, arguments, raise_on_error=False)
        return background_result(reply, workspace=tool in config.workspace_tools)


async def execute_background(
    server_name: str,
    config: MCPServerConfig,
    uploads: Uploads,
    job: JobRequest,
    *,
    on_progress: Progress,
    on_log: Log,
) -> TaskResult:
    """从队列还原参数，核验文件后只发送 MCP 工具定义中的命名参数。

    Args:
        server_name: 注册此任务的服务名。
        config: 本次启动时该服务的配置。
        uploads: 校验原件归属、打开工作区的共享服务。
        job: 提交时持久化的任务。
        on_progress: 标准 MCP 进度通知的接收器。
        on_log: 标准 MCP 日志通知的接收器。
    """
    prefix = f"mcp.{server_name}."
    tool = job.kind.removeprefix(prefix)
    if not job.kind.startswith(prefix) or tool not in config.background_tools:
        raise WorkspaceError(403, "未登记此 MCP 后台工具。")
    cwd = None
    if config.transport == "stdio":
        files, cwd = await uploads.workspaces.local_task(job.owner, job.session_id, job.project)
    else:
        files = await uploads.workspaces.for_task(
            job.owner, job.session_id, job.project, config.environment,
        )
    try:
        task = job.workspace_task
        if task is None:
            raise ValueError
        arguments = dict(task.parameters)
        mapping = config.workspace_tools.get(tool)
        inputs = mapping.inputs if mapping else None
        directory = mapping.output_directory if mapping else None
        if (task.inputs and not inputs) or (task.output_directory and not directory):
            raise ValueError
        if inputs in arguments or directory in arguments:
            raise ValueError
        if mapping:
            resolved = await task.resolve_inputs(files, uploads)
            if inputs:
                arguments[inputs] = resolved
            if directory:
                arguments[directory] = task.output_directory
        check_size(arguments, 256 * 1024)
    except ValueError:
        raise WorkspaceError(422, "MCP 任务参数或文件引用无效，请检查参数、长度和工作区映射。") from None
    return await call_background(server_name, config, cwd, tool, arguments, on_progress, on_log)
