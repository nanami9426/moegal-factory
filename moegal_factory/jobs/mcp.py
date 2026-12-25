"""按服务独立限流的 MCP 后台任务。"""

import asyncio
from functools import partial

from ..mcp.client import execute_background
from ..mcp.config import MCPServerConfig
from ..workspaces.uploads import Uploads
from .managed import ManagedExecutor, ManagedRun, safe_text

_MAX_COUNT = 2**53 - 1  # 前端 JavaScript 能准确表示的最大整数。


def _progress(
    run: ManagedRun,
    progress: float,
    total: float | None,
    message: str | None,
) -> None:
    """将 MCP 进度通知映射到任务面板，无总数时只保留文字。

    Args:
        run: 拥有该进度通知的后台任务。
        progress: 服务报告的累计工作量，单位由工具定义。
        total: 工具报告的总工作量，可省略。
        message: 工具当前阶段或提示。
    """
    if type(progress) not in (int, float) or not 0 <= progress <= _MAX_COUNT:
        return
    if total is not None and (
        type(total) not in (int, float) or not 0 < total <= _MAX_COUNT or progress > total
    ):
        return
    name = safe_text(message, 128).strip() if isinstance(message, str) else ""
    run.snapshot.pop("stage", None)
    if total is None:
        # MCP 允许工具只报告绝对进度，无法从数值本身推断百分比。
        run.snapshot.pop("progress", None)
    elif int(progress) == progress and int(total) == total:
        completed, count = int(progress), int(total)
        run.snapshot["progress"] = completed * 100 // count
        if name:
            run.snapshot["stage"] = {"name": name, "completed": completed, "total": count}
            return
    else:
        run.snapshot["progress"] = int(progress * 100 / total)
    if name:
        run.output("stdout", name + "\n")


class MCPExecutor(ManagedExecutor):
    """在任务状态落库后，通过独立的 MCP 客户端调用后台工具。

    Args:
        server_name: 配置中唯一的服务名。
        config: 对应的连接方式、后台工具、并发数与超时。
        uploads: 原件和工作区服务，用于运行前重新核验文件。
    """

    def __init__(self, server_name: str, config: MCPServerConfig, uploads: Uploads) -> None:
        backend = f"mcp.{server_name}"
        kinds = tuple(f"{backend}.{name}" for name in config.background_tools) if config.enabled else ()
        super().__init__(backend, kinds, config.max_concurrency)
        self.server_name = server_name
        self.config = config
        self.uploads = uploads

    async def execute(self, run: ManagedRun) -> dict:
        """一次调用只接受声明的工作区文件，交给 JobQueue 核验并生成引用。"""
        run.output("stdout", "开始执行 MCP 任务。\n")
        async with asyncio.timeout(self.config.timeout_seconds):
            reply = await execute_background(
                self.server_name, self.config, self.uploads, run.job,
                on_progress=partial(_progress, run), on_log=run.output,
            )
        result = reply.result
        if result is None or reply.artifacts or {"artifacts", "outputs"} & result.keys():
            return run.failed("execution", "MCP 工具返回了无效的结果或文件声明。")
        if "error_type" in result:
            return run.finish("failed", result)
        snapshot = run.finish("completed", result)
        if reply.outputs:
            snapshot["outputs"] = [item.model_dump(exclude_unset=True) for item in reply.outputs]
        return snapshot
