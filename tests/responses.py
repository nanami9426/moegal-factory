"""用真实 OpenAI SDK 解析的离线 Responses 请求样本。"""

import json
from uuid import uuid4

import httpx2


def response_reply(
    request: dict,
    text: str = "完成",
    *,
    tool: str | None = None,
    args: dict | None = None,
    error: dict | None = None,
    usage: dict | None = None,
) -> httpx2.Response:
    """模拟一轮 Responses 请求，可返回 JSON 或按顺序发送 SSE。

    Args:
        request: SDK 发出的请求体，决定模型和传输方式。
        text: 普通回复或失败前的部分正文。
        tool: 需要模型发起的函数调用名，调用前带一个加密推理项。
        args: 函数参数。
        error: 模拟上游在 HTTP 200 内报告失败。
        usage: 覆盖默认的 Responses 用量明细。
    """
    key = uuid4().hex
    if tool:
        output = [
            {"id": "rs_" + key, "type": "reasoning", "summary": [], "encrypted_content": "opaque-reasoning"},
            {"id": "fc_" + key, "type": "function_call", "call_id": "call_" + key, "name": tool,
             "arguments": json.dumps(args or {}), "status": "completed"},
        ]
    else:
        output = [{"id": "msg_" + key, "type": "message", "role": "assistant", "status": "completed",
                   "content": [{"type": "output_text", "text": text, "annotations": []}]}]
    base = {"id": "resp_" + key, "object": "response", "model": request["model"], "created_at": 1,
            "tools": [], "tool_choice": "auto", "parallel_tool_calls": True, "store": False}
    status = "failed" if error else "completed"
    if usage is None:
        usage = {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 60},
                 "output_tokens": 8, "output_tokens_details": {"reasoning_tokens": 3}, "total_tokens": 108}
    final = {**base, "output": output, "status": status, "error": error, "usage": usage}
    if not request.get("stream"):
        return httpx2.Response(200, json=final)
    events = [{"type": "response.created", "response": {**base, "status": "in_progress", "output": []}}]
    for index, item in enumerate(output):
        initial = {"type": item["type"], "id": item["id"], "status": "in_progress"}
        if item["type"] == "function_call":
            initial.update(name=tool, call_id=item["call_id"], arguments="")
        elif item["type"] == "message":
            initial.update(role="assistant", content=[])
        else:
            initial.update(summary=[])
        events.append({"type": "response.output_item.added", "output_index": index, "item": initial})
        if item["type"] == "message":
            events.append({"type": "response.output_text.delta", "output_index": index, "item_id": item["id"],
                           "content_index": 0, "delta": text, "logprobs": []})
        elif item["type"] == "function_call":
            events.append({"type": "response.function_call_arguments.delta", "output_index": index,
                           "item_id": item["id"], "delta": item["arguments"]})
        events.append({"type": "response.output_item.done", "output_index": index, "item": item})
    events.append({"type": "response." + status, "response": final})
    stream = "".join(f"event: {event['type']}\ndata: {json.dumps(dict(event, sequence_number=i))}\n\n"
                     for i, event in enumerate(events))
    return httpx2.Response(200, headers={"Content-Type": "text/event-stream"}, content=stream)
