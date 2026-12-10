"""Observe one agent run. Trace records never enter model history."""
import asyncio
import base64
import hashlib
import json
import time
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
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.messages import BinaryContent, CompactionPart, DataCapabilityPart, ModelRequest, UserPromptPart

from .policy import ExecutionReminder, LocalDatePart, TaskWaitPart

PRIVATE_FIELDS = {
    "authorization", "api_key", "x_api_key", "cookie", "set_cookie", "signature", "extra_headers", "headers",
    "thinking_signature", "thought_signature", "encrypted_content", "provider_details", "provider_response_id",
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
    """轨迹只记录图片头部尺寸，不保留像素。"""
    try:
        with Image.open(BytesIO(data)) as image:
            return {"width": image.width, "height": image.height}
    except (OSError, ValueError, Image.DecompressionBombError):
        return {}


def now():
    return datetime.now(UTC).isoformat()


class TraceRecord:
    def __init__(self, run, kind, label, **fields):
        self.run = run
        self.header = dict(id=f"1{time.time_ns():020d}-{uuid4().hex}", kind=kind, label=label,
                           turn=run.turn, attempt=run.attempt, step=run.step, purpose=run.purpose,
                           started=now(), ended=None, status="running", **fields)

    def write(self, **body):
        self.run.emit(self.run.session, self.header.copy(), body)

    def finish(self, status="completed", **body):
        if self.header["status"] == "running":
            self.header.update(status=status, ended=now())
            if self.header["kind"] == "model" and body.get("error"):
                self.header["reason"] = {k: v for k, v in body["error"].items() if k in ("type", "code", "status_code")}
            self.write(**body)


def error_info(exc):
    # Upstream exception strings can embed complete URLs, headers or internal server details.
    if isinstance(exc, ModelRetry):
        return {"type": "ModelRetry", "message": exc.message}
    return {"type": type(exc).__name__, "status_code": getattr(exc, "status_code", None)}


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
            self.new_model_call(model.model_name, None, "准备中")
        else:
            self.new_model_call(model.model_name, {
                "messages": [{"kind": m.kind, "parts": clean(m.parts)} for m in request_context.messages],
                "instructions": instructions, "tools": clean(list(params.declared_tool_defs.values())),
                "settings": clean(request_context.model_settings),
            }, "SDK")
        return request_context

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
        self.model_call = self.start("model", name, data=data, source=source, request_attempt=self.model_attempt,
                                     retry_reason=reason, contexts=self.context_ids)
        return self.model_call

    async def after_model_request(self, ctx, *, request_context, response):
        if record := self.model_call:
            record.header["usage"] = clean(response.usage) if response.usage.total_tokens else None
            record.finish("completed" if response.state == "complete" else "interrupted",
                          output={"parts": clean(response.parts), "finish_reason": response.finish_reason})
        return response

    async def on_model_request_error(self, ctx, *, request_context, error):
        if self.model_call:
            self.model_call.finish(failure_status(error), error=error_info(error))
        raise error

    async def wrap_tool_execute(self, ctx, *, call, tool_def, args, handler):
        record = self.start("tool", call.tool_name, data=clean(args), call_id=call.tool_call_id)
        try:
            result = await handler(args)
        except BaseException as exc:
            record.finish(failure_status(exc), error=error_info(exc))
            raise
        data = clean(result)
        status = "completed"
        if isinstance(data, dict):
            if call.tool_name == "submit_command":
                record.header["job"] = data.get("id")
            if data.get("status") == "interrupted":
                status = "interrupted"
            elif data.get("error") or data.get("status") == "failed" or data.get("exit_code") not in (None, 0):
                status = "failed"
        record.finish(status, output=data)
        return result


async def upstream_request(request: httpx.Request | httpx2.Request) -> None:
    run = active_model.get()
    if run is None or not request.url.path.endswith("/chat/completions"):
        return
    data = clean(json.loads(request.content))
    record = run.model_call
    if record is None or record.header.get("source") == "上游":
        if record:
            record.finish("failed", error={"type": "上游传输重试"})
        record = run.new_model_call(data.get("model", "模型"), data, "上游")
    else:
        record.header["source"] = "上游"
        record.write(input=data)
    # 稳定指纹方便从轨迹区分工具定义变化，与上游实际返回的缓存使用量对照。
    record.header["tool_schema_hash"] = hashlib.sha256(
        json.dumps(data.get("tools", []), ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()
    request.extensions["moegal_trace"] = record


async def upstream_response(response):
    record = response.request.extensions.get("moegal_trace")
    if not record:
        return
    record.header["http_status"] = response.status_code
    if "text/event-stream" not in response.headers.get("content-type", ""):
        await response.aread()
        try:
            data = clean(response.json())
        except ValueError:
            data = {"status_code": response.status_code}
        record.write(wire_response=data)
        if response.is_error:
            error = data.get("error") if isinstance(data, dict) else None
            record.finish("failed", error={"status_code": response.status_code,
                                          "code": error.get("code") if isinstance(error, dict) else None})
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
                            batch.append(clean(json.loads(line[5:])))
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
