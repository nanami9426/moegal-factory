"""使用 Pydantic AI 发现工具，在真实调用之前区分直接调用和任务提交。"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from pydantic_ai.mcp import CallToolFunc
from pydantic_ai.tools import RunContext, ToolDefinition
from pydantic_ai.toolsets import AbstractToolset

from ..workspaces.client import WorkspaceFiles
from ..workspaces.tasks import TaskInput, WorkspaceTask
from ..workspaces.uploads import Uploads
from .client import connected
from .config import MCPConfig, MCPServerConfig, WorkspaceMapping, supported_name
from .results import check_size

if TYPE_CHECKING:
    from ..chat.jobs import RunJobs

logger = logging.getLogger(__name__)


def _background_definition(tool: ToolDefinition, mapping: WorkspaceMapping | None) -> ToolDefinition:
    """让模型看到提交回执和可填写的文件引用，避免把最终结果误当成即时返回值。"""
    schema = dict(tool.parameters_json_schema)
    properties = dict(schema.get("properties", {}))
    if mapping and mapping.inputs:
        properties[mapping.inputs] = {
            "type": "array", "items": TaskInput.model_json_schema(), "maxItems": 64,
            "description": "上传原件传 upload_id，普通文件传工作区相对路径 path。可附 version 和 role。",
        }
    if mapping and mapping.output_directory:
        properties[mapping.output_directory] = {
            "type": "string", "description": "工作区内的普通相对目录。空字符串代表根目录。",
        }
    schema["properties"] = properties
    return replace(
        tool, parameters_json_schema=schema, return_schema=None, include_return_schema=False,
        description=f"{tool.description or tool.name}\n提交后台任务，立即返回任务编号。用 get_task_result 查询最终结果。",
        sequential=True, metadata={**(tool.metadata or {}), "moegal_background": True},
    )


async def _submit(
    jobs: "RunJobs",
    server: str,
    name: str,
    arguments: dict[str, Any],
    mapping: WorkspaceMapping | None,
) -> dict[str, Any]:
    """把配置指定的参数保存为工作区引用，其余工具参数按原名保留。"""
    params = dict(arguments)
    try:
        check_size(params, 256 * 1024)
        inputs = params.pop(mapping.inputs, []) if mapping and mapping.inputs else []
        directory = params.pop(mapping.output_directory, "") if mapping and mapping.output_directory else ""
        WorkspaceTask(inputs=inputs, output_directory=directory, parameters=params)
    except (TypeError, ValueError):
        return {"error": "请检查 MCP 工具参数或文件引用，参数总大小不能超过 256 KiB。"}
    return await jobs.submit_task(
        f"mcp.{server}.{name}", params, f"{server} · {name}", inputs=inputs, output_directory=directory,
    )


async def _attach(
    stack: AsyncExitStack,
    server: str,
    config: MCPServerConfig,
    files: WorkspaceFiles,
    session_id: str,
    uploads: Uploads,
    jobs: "RunJobs | None",
    before_call: Callable[[], Awaitable[None]],
) -> AbstractToolset:
    """连接一个服务。回调仅在本轮有效，后台执行器不会持有这条连接。

    Args:
        stack: 负责关闭本服务连接的上下文栈。
        server: 配置中的服务名。
        config: 本轮可见的服务配置。
        files: 绑定到当前账号和环境的工作区。
        session_id: 发起调用的会话编号。
        uploads: 与上传接口共用的工作区服务。
        jobs: 本轮的后台任务入口。
        before_call: 在发起工具调用前经过会话中止检查。
    """
    def prepare(ctx: RunContext, tools: list[ToolDefinition]) -> list[ToolDefinition]:
        available = []
        for tool in tools:
            if not supported_name(server, tool.name):
                continue
            if tool.name in config.background_tools:
                if jobs and jobs.can_submit(f"mcp.{server}.{tool.name}"):
                    available.append(_background_definition(tool, config.workspace_tools.get(tool.name)))
            else:
                available.append(replace(tool, sequential=True))
        # 服务重连后发现顺序可能改变。只排序可见声明，不改变工具调用的执行顺序。
        return sorted(available, key=lambda tool: tool.name)

    async def route(ctx: RunContext, call: CallToolFunc, name: str, arguments: dict[str, Any]) -> Any:
        await before_call()
        if name in config.background_tools:
            if jobs is None:
                return {"error": "MCP 后台任务不可用。"}
            return await _submit(jobs, server, name, arguments, config.workspace_tools.get(name))
        try:
            async with asyncio.timeout(config.timeout_seconds):
                return await call(name, arguments)
        except Exception as exc:
            # 不向模型传递可能含有地址、令牌或系统路径的异常文本。
            logger.warning("MCP 服务 %s 工具 %s 调用失败 (%s)", server, name, type(exc).__name__)
            return {"error": "MCP 调用失败或超时。请核对执行结果，避免重复操作。"}

    cwd = None
    if config.transport == "stdio":
        project = str(files.project_id) if files.project_id else None
        _, cwd = await uploads.workspaces.local_task(files.owner, session_id, project)
    tools = await stack.enter_async_context(connected(server, config, cwd, process_tool_call=route))
    async with asyncio.timeout(config.connect_timeout_seconds):
        await tools.list_tools()
    return tools.prepared(prepare).prefixed(f"mcp_{server}_")


async def discover(
    stack: AsyncExitStack,
    config: MCPConfig,
    files: WorkspaceFiles,
    session_id: str,
    uploads: Uploads,
    jobs: "RunJobs | None",
    before_call: Callable[[], Awaitable[None]],
) -> list[AbstractToolset]:
    """只打开本轮环境中的服务，单个服务不可用时仍保留其他工具。

    Args:
        stack: 轮次退出时关闭服务和本机临时目录。
        config: 已登记的服务目录。
        files: 当前账号和会话已绑定的工作区。
        session_id: 当前会话编号。
        uploads: 用于取得本机工作目录的工作区服务。
        jobs: 与本轮绑定的任务提交入口。
        before_call: 调用前等待会话完成正在进行的中止操作。
    """
    toolsets = []
    # 配置表的书写顺序不应影响模型请求的工具前缀。
    for name, server in sorted(config.servers.items()):
        if not server.enabled or server.environment != files.execution_environment:
            continue
        try:
            async with AsyncExitStack() as connection:
                toolsets.append(await _attach(
                    connection, name, server, files, session_id, uploads, jobs, before_call,
                ))
                stack.push_async_exit(connection.pop_all())
        except Exception as exc:
            logger.warning("未能发现 MCP 服务 %s 的工具 (%s)", name, type(exc).__name__)
    return toolsets
