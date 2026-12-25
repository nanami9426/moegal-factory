"""把 MCP 的结构化结果或文本结果接入任务面板。"""

import json
from typing import Any

from fastmcp.client.client import CallToolResult

from ..jobs.results import TaskResult, check_task_json


def check_size(value: dict[str, Any], limit: int) -> None:
    """限制进入队列和聊天记录的 JSON 大小，大文件只传工作区引用。"""
    check_task_json(value)
    if len(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()) > limit:
        raise ValueError("MCP 数据过大，请将大文件保存在工作区并传递文件引用。")


def background_result(reply: CallToolResult, *, workspace: bool) -> TaskResult:
    """读取标准 MCP 结果，只有启用工作区映射的工具才可声明输出路径。

    Args:
        reply: FastMCP 保留了原始结构化内容的调用结果。
        workspace: 此工具是否已经绑定工作区结果核验。
    """
    if reply.is_error:
        return TaskResult(result={"error_type": "execution", "message": "MCP 服务报告工具执行失败。"})
    if reply.structured_content is not None:
        result = dict(reply.structured_content)
    else:
        # 任务快照不保存图片或音频正文。前台工具仍使用 SDK 的多模态返回值。
        text = "\n".join(item.text for item in reply.content if item.type == "text")
        result = {"message": text} if text else {}
        if other := [item.type for item in reply.content if item.type != "text"]:
            result.update(content_types=other, warnings=["后台任务只保存文本和结构化结果，未保存内嵌媒体。"])
    check_size(result, 1024 * 1024)
    if not workspace:
        # 其他服务的同名业务字段不能作为 Factory 文件声明或执行失败的依据。
        return TaskResult(result={"data": result} if {"outputs", "artifacts", "error_type"} & result.keys() else result)
    if "artifacts" in result or (
        "error_type" in result and result["error_type"] not in ("input", "dependency", "execution")
    ):
        raise ValueError("无效的 MCP 工作区任务结果。")
    outputs = result.pop("outputs", [])
    return TaskResult(result=result, outputs=outputs)
