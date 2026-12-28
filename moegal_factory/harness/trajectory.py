"""Observe one agent run. Trace records never enter model history."""
import asyncio
import base64
import hashlib
import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import fields, is_dataclass
from datetime import UTC, datetime
from io import BytesIO
from uuid import uuid4

import httpx
import httpx2
from PIL import Image
from pydantic import BaseModel
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import ModelAPIError, ModelRequestRejectedError, ModelRetry
from pydantic_ai.messages import (
    BinaryContent, CompactionPart, DataCapabilityPart, ModelMessage, ModelRequest,
    ToolCallPart, ToolReturnPart, UserPromptPart,
)
from pydantic_ai.models.openai import OpenAIResponsesModel

from .image_budget import INDEX_KEY, OFFLOAD_KEY, VISIBLE_KEY, ImageBudget
from .policy import ExecutionReminder, LocalDatePart, TaskWaitPart

PRIVATE_FIELDS = {
    "authorization", "api_key", "x_api_key", "cookie", "set_cookie", "signature", "extra_headers", "headers",
    "thinking_signature", "thought_signature", "encrypted_content", "provider_details", "provider_response_id",
    INDEX_KEY, OFFLOAD_KEY, VISIBLE_KEY,
}


def clean(value):
    """Keep model-facing values and omit credentials and opaque provider metadata."""
    if isinstance(value, BinaryContent):
        metadata = image_metadata(value.data) if value.is_image else {}
        return {"type": "image" if value.is_image else "binary", "media_type": value.media_type, **metadata,
                "identifier": value.identifier, "bytes": len(value.data),
                "sha256": hashlib.sha256(value.data).hexdigest()}
    if isinstance(value, str) and value.startswith("data:image/") and ";base64," in value:
        mime, encoded = value[5:].split(";base64,", 1)
        try:
            data = base64.b64decode(encoded, validate=True)
            metadata = image_metadata(data)
        except ValueError:
            metadata = {}
        return {"type": "image", "media_type": mime, **metadata, "encoded_bytes": len(encoded), "omitted": True}
    if isinstance(value, bytes):
        return {"type": "binary", "bytes": len(value), "sha256": hashlib.sha256(value).hexdigest()}
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    elif is_dataclass(value) and not isinstance(value, type):
        value = {f.name: getattr(value, f.name) for f in fields(value)}
    if isinstance(value, dict):
        if "moegal_turn" in value and "occurrence_id" in value:
            value = {k: v for k, v in value.items() if k != "occurrence_id"}
        return {str(k): clean(v) for k, v in value.items()
                if str(k).lower().replace("-", "_") not in PRIVATE_FIELDS}
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (int, float, bool, str)) or value is None:
        return value
    return {"type": type(value).__name__}


def image_metadata(data: bytes) -> dict:
    """从图片头部读取尺寸。"""
    try:
        with Image.open(BytesIO(data)) as image:
            return {"width": image.width, "height": image.height}
    except (OSError, ValueError, Image.DecompressionBombError):
        return {}


def projected_images(
    messages: list[ModelMessage],
    *,
    responses: bool = False,
) -> list[tuple[str, str, str | None]]:
    """按适配器发送顺序记录图片标识和指纹。

    Args:
        messages: 图片引用已经展开的 SDK 消息。
        responses: Responses 在工具结果原位发送图片，Chat 将工具图片放在当前请求的用户内容之后。
    """
    result = []
    for message in messages:
        if not isinstance(message, ModelRequest):
            continue
        tool_images = []
        for part in message.parts:
            if not isinstance(part, (UserPromptPart, ToolReturnPart)):
                continue
            target = tool_images if not responses and isinstance(part, ToolReturnPart) else result
            call_id = part.tool_call_id if isinstance(part, ToolReturnPart) else None
            for item in part.content if isinstance(part.content, (list, tuple)) else [part.content]:
                if isinstance(item, BinaryContent) and item.is_image:
                    target.append((item.identifier, hashlib.sha256(item.data).hexdigest(), call_id))
        result.extend(tool_images)
    return result


def wire_image_slots(payload: dict) -> Iterator[tuple[int, int, dict, str]]:
    """枚举图片在原始请求中的位置和可原位读写 URL 的字典、字段名。

    Args:
        payload: 采集或导出时的上游请求副本。消息下标对应 messages 或 input 的原始位置。
    """
    items = payload.get("messages", payload.get("input"))
    if not isinstance(items, list):
        return
    for m, item in enumerate(items):
        content = item.get("output" if item.get("type") == "function_call_output" else "content")
        if not isinstance(content, list):
            continue
        for p, block in enumerate(content):
            if not isinstance(block, dict):
                continue
            if block.get("type") == "input_image":
                yield m, p, block, "image_url"
            elif block.get("type") == "image_url" and isinstance(block.get("image_url"), dict):
                yield m, p, block["image_url"], "url"


def capture_images(
    payload: dict,
    sources: list[tuple[str, str, str | None]],
) -> tuple[list[dict], dict[tuple[str, str], bytes], int]:
    """把上游请求副本里的 data URL 拆成事件内的位置记录和可去重的图片字节。

    Args:
        payload: 从实际 HTTP 请求解析出的独立 JSON 对象。
        sources: SDK 消息按发送顺序提供的来源。仅在有序指纹完全匹配时绑定。
    """
    images = []
    decoded = []
    count = 0
    for m, p, parent, key in wire_image_slots(payload):
        count += 1
        url = parent.get(key)
        if not isinstance(url, str) or not url.startswith("data:image/") or ";base64," not in url:
            continue
        mime, encoded = url[5:].split(";base64,", 1)
        summary = {"type": "image", "media_type": mime, "encoded_bytes": len(encoded), "omitted": True}
        try:
            data = base64.b64decode(encoded, validate=True)
        except ValueError:
            data = None
        else:
            summary.update(image_metadata(data), bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
        parent[key] = summary
        images.append({"message": m, "part": p, **summary})
        decoded.append(data)
    assets = {}
    if [s[1] for s in sources] == [image.get("sha256") for image in images]:
        for image, data, (source, digest, call_id) in zip(images, decoded, sources):
            assert data is not None
            image.update(source_id=source, call_id=call_id)
            assets[source, digest] = data
    return images, assets, count


def now():
    return datetime.now(UTC).isoformat()


class TraceRecord:
    def __init__(self, run, kind, label, **fields):
        self.run = run
        self.wire_error: dict[str, str | int] = {}
        self.header = dict(id=f"1{time.time_ns():020d}-{uuid4().hex}", kind=kind, label=label,
                           turn=run.turn, attempt=run.attempt, step=run.step, purpose=run.purpose,
                           started=now(), ended=None, status="running", **fields)

    def write(self, **body):
        self.run.emit(self.run.session, self.header.copy(), body)

    def finish(self, status="completed", **body):
        # 流式 SDK 可能先用中断的部分响应收尾，再抛出真正的上游异常。
        # 允许明确的失败补全该事件，已保存的部分正文由存储层保留。
        if self.header["status"] == "running" or (
            self.header["kind"] == "model" and self.header["status"] == "interrupted"
            and status == "failed" and body.get("error")
        ):
            self.header.update(status=status, ended=now())
            if self.header["kind"] == "model" and status != "completed" and self.run.image_budget:
                if any(item["new"] and not item["temporary"] for item in self.run.image_budget["items"]):
                    self.header["checkpoint"] = "discarded"
            if self.header["kind"] == "model" and body.get("error"):
                if self.header.get("source") == "准备中":
                    self.header["source"] = "SDK"
                # Responses 的失败事件可能有完整错误正文，而 SDK 只传出错误码。
                body["error"] = {**self.wire_error, **body["error"]}
                self.header["reason"] = {
                    k: v for k, v in body["error"].items()
                    if k in ("type", "code", "status_code", "provider_type", "message") and v is not None
                }
            self.write(**body)


def provider_error_info(body: object) -> dict[str, str | int]:
    """从上游返回的错误正文提取可读原因，不使用可能包含凭证的 SDK 异常字符串。

    Args:
        body: 上游响应 JSON、错误事件或非 JSON 错误正文。
    """
    error = body.get("error", body) if isinstance(body, dict) else body
    if isinstance(error, str):
        if isinstance(body, dict):
            error = {**body, "message": error}
        else:
            return {"message": error}
    if not isinstance(error, dict):
        return {}
    result = {}
    for source, target in (("code", "code"), ("type", "provider_type"), ("message", "message")):
        value = error.get(source)
        if isinstance(value, str):
            result[target] = value
        elif source == "code" and isinstance(value, int):
            result[target] = value
    return result


def error_info(exc: BaseException) -> dict[str, object]:
    """提取可存入轨迹的结构化异常信息，不保存 SDK 拼接的异常字符串。

    Args:
        exc: 模型调用或工具执行中抛出的异常。
    """
    if isinstance(exc, ModelRetry):
        return {"type": "ModelRetry", "message": exc.message}
    info = {"type": type(exc).__name__, "status_code": getattr(exc, "status_code", None)}
    if isinstance(exc, ModelAPIError):
        # SDK 也会把 HTTP 200 流中的 error 事件转换为 ModelAPIError。
        body = clean(exc.body)
        if isinstance(body, str) and len(body) > 4096:
            body = {"body_omitted": "非 JSON 错误正文超过 4096 字符"}
        info.update(provider_error_info(body))
        if exc.provider_error_code is not None:
            info["code"] = exc.provider_error_code
        if exc.provider_error_type is not None:
            info["provider_type"] = exc.provider_error_type
        if body is not None:
            info["body"] = body
        elif (isinstance(exc, ModelRequestRejectedError) and info["status_code"] is None
              and not exc.in_stream and not exc.provider_error_code and not exc.provider_error_type):
            # 本地校验错误没有结构化正文。只翻译已知原因，避免把请求或凭证从异常文本带入轨迹。
            if "OpenAI rejects tools" in exc.message and "Chat Completions" in exc.message:
                info["message"] = "SDK 拒绝在 Chat Completions 中同时使用推理和工具，请改用 Responses API。"
            else:
                info["message"] = "SDK 在发送前拒绝了模型请求，请检查模型能力和请求参数。"
        if exc.in_stream:
            info["in_stream"] = True
    return info


def failure_status(exc):
    return "interrupted" if isinstance(exc, (asyncio.CancelledError, GeneratorExit)) else "failed"


active_model = ContextVar("moegal_trace_model", default=None)


@contextmanager
def trace_scope(trace):
    token = active_model.set(trace)
    try:
        yield
    finally:
        active_model.reset(token)


class RunTrace(AbstractCapability):
    def __init__(self, emit, session, turn, attempt=1, purpose="回复"):
        self.emit, self.session, self.turn = emit, session, turn
        self.attempt, self.purpose, self.step = attempt, purpose, 0
        self.model_call = None
        self.model_attempt = 0
        self.injections = {}
        self.context_ids = []
        self.image_sources = []
        self.image_budget: ImageBudget | None = None
        self.pending_tools = {}

    def child(self, purpose):
        return RunTrace(self.emit, self.session, self.turn, self.attempt, purpose)

    def start(self, kind, label, *, data=None, **fields):
        record = TraceRecord(self, kind, label, **fields)
        record.write(input=data)
        return record

    def note(self, kind, label, data, **fields):
        record = TraceRecord(self, kind, label, **fields)
        if kind == "user":
            record.finish(input=data)
        else:
            record.finish(output=data)
        return record

    async def wrap_model_request(self, ctx, *, request_context, handler):
        self.step += 1
        self.model_attempt = 0
        token = active_model.set(self)
        try:
            return await handler(request_context)
        except BaseException as exc:
            if self.model_call:
                self.model_call.finish(failure_status(exc), error=error_info(exc))
            raise
        finally:
            active_model.reset(token)

    async def prepare_model_request(self, ctx, request_context):
        # After compaction and enqueue draining. Keep the step ID on each injected part.
        self.context_ids = []
        for m in request_context.messages:
            if not isinstance(m, ModelRequest):
                continue
            for p in m.parts:
                if isinstance(p, CompactionPart):
                    label = "压缩摘要"
                elif isinstance(p, LocalDatePart) and m.run_id in (ctx.run_id, None):
                    label = "本轮日期"
                elif isinstance(p, ExecutionReminder) and m.run_id in (ctx.run_id, None):
                    label = "执行提醒"
                elif isinstance(p, TaskWaitPart):
                    label = "等待后台任务"
                elif isinstance(p, DataCapabilityPart) and m.run_id in (ctx.run_id, None):
                    label = "后台任务通知" if hasattr(p, "job_id") else "用户中止通知"
                elif (isinstance(p, UserPromptPart) and m.run_id in (ctx.run_id, None) and isinstance(p.content, str)
                      and p.content.startswith("模型已从 ") and len(m.parts) > 1 and p is not m.parts[0]):
                    label = "模型切换"
                else:
                    continue
                key = (label, getattr(p, "timestamp", None), str(p.content))
                self.link_context(key, label, clean(p), job=getattr(p, "job_id", None))
        params = request_context.model_request_parameters
        instructions = clean(params.instruction_parts)
        if instructions:
            self.link_context(("instructions", json.dumps(instructions, sort_keys=True)), "系统指令", instructions)
        model = request_context.model
        if getattr(model.provider, "moegal_wire_trace", False) is True:
            self.image_sources = projected_images(
                request_context.messages, responses=isinstance(model, OpenAIResponsesModel),
            )
            self.new_model_call(model.model_name, None, "准备中")
        else:
            self.new_model_call(model.model_name, {
                "messages": [{"kind": m.kind, "parts": clean(m.parts)} for m in request_context.messages],
                "instructions": instructions, "tools": clean(list(params.declared_tool_defs.values())),
                "settings": clean(request_context.model_settings),
            }, "SDK")
            self.link_results({p.tool_call_id for m in request_context.messages if isinstance(m, ModelRequest)
                               for p in m.parts if isinstance(p, ToolReturnPart)})
        return request_context

    def link_results(self, call_ids: set[str]) -> None:
        """将工具执行关联到首次携带该结果的请求。

        Args:
            call_ids: 在当前请求中观察到的工具结果 ID。
        """
        for call_id in call_ids:
            if tool := self.pending_tools.pop(call_id, None):
                tool.header["consumed_by"] = self.model_call.header["id"]
                tool.write()

    def link_context(self, key, label, data, **fields):
        if key not in self.injections:
            self.injections[key] = self.note("context", label, data, **fields).header["id"]
        self.context_ids.append({"id": self.injections[key], "label": label})

    def new_model_call(self, name, data, source):
        self.model_attempt += 1
        reason = None
        if self.model_call and self.model_attempt > 1:
            self.model_call.finish("failed", error={"type": "模型请求重试"})
            reason = self.model_call.header.get("reason")
        self.model_call = self.start("model", name, data=data, source=source, links_version=1, request_attempt=self.model_attempt,
                                     retry_reason=reason, contexts=self.context_ids)
        if self.image_budget is not None:
            # 详情独立保存选图依据，不能写入上游请求 JSON 或 SSE 列表。
            self.model_call.write(image_budget=self.image_budget)
        return self.model_call

    async def after_model_request(self, ctx, *, request_context, response):
        if record := self.model_call:
            record.header["usage"] = clean(response.usage) if response.usage.total_tokens else None
            record.header["output_calls"] = [p.tool_call_id for p in response.parts if isinstance(p, ToolCallPart)]
            record.finish("completed" if response.state == "complete" else "interrupted",
                          output={"parts": clean(response.parts), "finish_reason": response.finish_reason})
        return response

    async def on_model_request_error(self, ctx, *, request_context, error):
        if self.model_call:
            self.model_call.finish(failure_status(error), error=error_info(error))
        raise error

    async def wrap_tool_execute(self, ctx, *, call, tool_def, args, handler):
        model = self.model_call
        requested_by = model.header["id"] if model and call.tool_call_id in model.header.get("output_calls", ()) else None
        record = self.start("tool", call.tool_name, data=clean(args), call_id=call.tool_call_id,
                            links_version=1, requested_by=requested_by)
        if requested_by:
            model.header["executions"] = [*model.header.get("executions", []),
                                          {"id": record.header["id"], "name": call.tool_name}]
            model.write()
        self.pending_tools[call.tool_call_id] = record
        try:
            result = await handler(args)
        except BaseException as exc:
            record.finish(failure_status(exc), error=error_info(exc))
            raise
        data = clean(result)
        status = "completed"
        if isinstance(data, dict):
            if call.tool_name in {"submit_command", "cancel_task"} or (
                call.tool_name.startswith("mcp_") and (tool_def.metadata or {}).get("moegal_background")
            ):
                record.header["job"] = data.get("id")
            if data.get("status") == "interrupted":
                status = "interrupted"
            elif data.get("error") or data.get("status") == "failed" or data.get("exit_code") not in (None, 0):
                status = "failed"
        record.finish(status, output=data)
        return result


def returned_calls(payload: dict) -> set[str]:
    """找到同一调用 ID 最近一次请求之后的结果，排除历史中已被复用的 ID。

    Args:
        payload: Chat Completions 或 Responses 的实际请求。
    """
    returned: set[str] = set()
    items = payload.get("messages", payload.get("input"))
    if not isinstance(items, list):
        return returned
    for item in items:
        if item.get("type") == "function_call":
            returned.discard(item["call_id"])
        elif item.get("type") == "function_call_output":
            returned.add(item["call_id"])
        elif item.get("role") == "assistant":
            returned.difference_update(call["id"] for call in item.get("tool_calls") or [])
        elif item.get("role") == "tool":
            returned.add(item["tool_call_id"])
    return returned


async def upstream_request(request: httpx.Request | httpx2.Request) -> None:
    run = active_model.get()
    if run is None or not request.url.path.endswith(("/chat/completions", "/responses")):
        return
    protocol = "responses" if request.url.path.endswith("/responses") else "chat_completions"
    parsed = json.loads(request.content)
    images, assets, count = capture_images(parsed, run.image_sources)
    data = clean(parsed)
    record = run.model_call
    if record is None or record.header.get("source") == "上游":
        if record:
            record.finish("failed", error={"type": "上游传输重试"})
        record = run.new_model_call(data.get("model", "模型"), None, "上游")
    record.header.update(source="上游", protocol=protocol, wire_version=1, image_count=count,
                         image_source_ids=list(dict.fromkeys(source for source, _ in assets)))
    if run.pending_tools:
        run.link_results(returned_calls(data))
    # 稳定指纹方便从轨迹区分工具定义变化，与上游实际返回的缓存使用量对照。
    record.header["tool_schema_hash"] = hashlib.sha256(
        json.dumps(data.get("tools", []), ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()
    record.write(input=data, wire_images=images, _image_bytes=assets, redacted=(parsed != data))
    request.extensions["moegal_trace"] = record


async def upstream_response(response: httpx.Response | httpx2.Response) -> None:
    """保存实际收到的上游响应，包括 HTTP 错误和已接收的 SSE 事件。

    Args:
        response: HTTP 客户端收到的响应；流式正文随 SDK 消费而记录。
    """
    record = response.request.extensions.get("moegal_trace")
    if not record:
        return
    record.header["http_status"] = response.status_code
    if response.is_error or "text/event-stream" not in response.headers.get("content-type", ""):
        await response.aread()
        try:
            data = clean(response.json())
        except ValueError:
            data = {"status_code": response.status_code}
            if response.is_error and response.text:
                if len(response.text) <= 4096:
                    data["message"] = response.text
                else:
                    data["body_omitted"] = "非 JSON 错误正文超过 4096 字符"
        record.write(wire_response=data)
        if isinstance(data, dict) and data.get("error"):
            record.wire_error = provider_error_info(data)
        if response.is_error:
            record.finish("failed", error={"type": "UpstreamHTTPError", "status_code": response.status_code,
                                          **provider_error_info(data)})
        return

    # Tap decoded bytes as the SDK consumes them. Preserve chunking, compression,
    # cancellation and backpressure. Only complete JSON events enter the ledger.
    original = response.aiter_bytes
    async def observed(chunk_size=None):
        buffer = bytearray()
        batch = []
        last_write = 0.0
        try:
            async for chunk in original(chunk_size):
                buffer.extend(chunk)
                while (end := buffer.find(b"\n")) >= 0:
                    line = bytes(buffer[:end]).strip()
                    del buffer[:end + 1]
                    if line.startswith(b"data:") and line[5:].strip() != b"[DONE]":
                        try:
                            event = clean(json.loads(line[5:]))
                            batch.append(event)
                            if isinstance(event, dict):
                                if event.get("type") == "response.failed":
                                    record.wire_error = provider_error_info(event.get("response"))
                                elif event.get("type") == "error" or event.get("error"):
                                    record.wire_error = provider_error_info(event)
                        except (ValueError, UnicodeError):
                            pass
                if batch and time.monotonic() - last_write >= .25:
                    record.write(chunks=batch)
                    batch = []
                    last_write = time.monotonic()
                yield chunk
        finally:
            if batch:
                record.write(chunks=batch)
    response.aiter_bytes = observed
