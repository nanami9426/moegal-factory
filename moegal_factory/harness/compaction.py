"""Build a shorter model request while keeping the session transcript append-only."""
from dataclasses import replace
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import (
    AgentRunError, ModelAPIError, ModelContextWindowExceededError, ModelHTTPError, RetryModelRequest, UnexpectedModelBehavior,
)
from pydantic_ai.messages import (
    CompactionPart, DataCapabilityPart, ModelMessage, ModelRequest, ModelResponse, ToolReturnPart, UserPromptPart,
)
from pydantic_ai.models import render_capability_parts
from pydantic_ai.usage import RequestUsage, RunUsage
from pydantic_ai_harness.compaction import (
    DEFAULT_CONTEXT_WINDOW, SummarizingCompaction, compact_now, estimate_context_tokens,
    estimate_message_tokens, estimate_token_count, resolve_context_window,
)

from ..chat.jobs import TaskEvent
from ..models.catalog import ModelOption
from .task_history import TaskOverview, bounded_task_history
from .policy import LocalDatePart
from .images import image_count
from .trajectory import error_info, failure_status


class ContextWindowFull(AgentRunError):
    def __init__(self):
        super().__init__("当前请求超过模型的上下文窗口。请缩短提问或选择窗口更大的模型。")


class CompactionStats(BaseModel):
    at: datetime
    trigger: Literal["auto", "overflow", "manual"]
    before_tokens: int
    after_tokens: int


SUMMARY_FOCUS = ("用中文写一份供下一步直接使用的简短摘要。保留用户目标和约束、已作决定、"
                 "文件路径和版本、关键工具结果和错误，以及尚待验证或完成的工作。"
                 "保留相关图片的轮次、图号、附件 ID 和已经得到的视觉结论；旧图可用 list_images、read_image 找回。"
                 "只写继续当前工作需要的后台任务 ID 和状态。旧任务概况和明细会单独提供。")


def _prune(messages: list[ModelMessage], cutoff: int, transcript: list[ModelMessage], task_budget: int):
    """Only replace known payloads. Track the retained tail when empty requests disappear."""
    old_ids, notices = bounded_task_history(transcript, messages[cutoff:], task_budget)
    keep = len(messages) - cutoff
    seen = set()
    result = list(messages)
    for index in reversed(range(len(messages))):
        message = messages[index]
        if not isinstance(message, ModelRequest):
            continue
        parts = list(message.parts)
        for i in reversed(range(len(parts))):
            part = parts[i]
            if isinstance(part, TaskOverview) or (isinstance(part, TaskEvent) and part.job_id in old_ids and part.stage == 2):
                # Regroup once at the newest old notice; earlier checkpoint copies are superseded.
                parts[i:i + 1] = notices
                notices = []
                continue
            if index < cutoff and isinstance(part, TaskEvent) and part.stage == 1 and part.job_id in old_ids:
                del parts[i]
                continue
            if not isinstance(part, ToolReturnPart) or part.outcome != "success":
                continue
            data = part.content.model_dump() if isinstance(part.content, BaseModel) else part.content
            if not isinstance(data, dict):
                continue
            if part.tool_name == "read_file" and all(isinstance(data.get(k), str) for k in ("path", "version", "content")):
                key = (data["path"], data["version"])
                if index < cutoff and key in seen:
                    parts[i] = replace(part, content={**data, "content": "（相同版本的正文见后续读取）"})
                seen.add(key)
            elif index < cutoff and part.tool_name == "run_command":
                clipped = {k: v[:512] + "\n… 中间输出已省略 …\n" + v[-1024:] for k, v in data.items()
                           if k in ("stdout", "stderr") and isinstance(v, str) and len(v) > 2048}
                if clipped:
                    parts[i] = replace(part, content={**data, **clipped, "truncated": True})
        if not parts and message.parts and not message.instructions:
            del result[index]
            if index >= cutoff:
                keep -= 1
        elif parts != list(message.parts):
            result[index] = replace(message, parts=parts)
    if notices:
        # A smaller model's checkpoint may have had room for no notices at all.
        for index, message in enumerate(result):
            if isinstance(message, ModelRequest):
                result[index] = replace(message, parts=[*message.parts, *notices])
                break
        else:
            result.insert(len(result) - keep, ModelRequest(parts=notices))
    return result, keep


def _tail_start(messages: list[ModelMessage], window: int, fraction: float, *, supports_images: bool = False) -> int:
    # Keep at least the newest request/response, even for very short manual sessions.
    counts = estimate_message_tokens(messages)
    # 供应商实际用量已包含此前图片；这里只为尚无响应的尾部补保守视觉预算。
    if supports_images:
        last = next((i for i in reversed(range(len(messages)))
                     if isinstance(messages[i], ModelResponse) and messages[i].usage.input_tokens), -1)
        for i in range(last + 1, len(messages)):
            counts[i] += image_count(messages[i:i + 1]) * 1024
    tokens = max(1, int(min(window, sum(counts)) * fraction))
    index = len(messages)
    while index and tokens > 0:
        if index < len(messages) and counts[index - 1] > 2 * tokens:
            break
        index -= 1
        tokens -= counts[index]
    return min(index, len(messages) - 1)


def _carry_events_and_prompt(original, reduced):
    # Carry typed notices from the pruned view and preserve the ongoing loop's user instruction.
    latest = next((m for m in reversed(original) if isinstance(m, ModelRequest)
                   and any(isinstance(p, UserPromptPart) for p in m.parts)), None)
    kept = [p for m in reduced if isinstance(m, ModelRequest) for p in m.parts]
    current_date = next((p for m in reversed(original) if isinstance(m, ModelRequest)
                         for p in reversed(m.parts) if isinstance(p, LocalDatePart)), None)
    missing = [p for m in original if isinstance(m, ModelRequest) for p in m.parts
               if ((m is latest and isinstance(p, UserPromptPart)) or
                   (isinstance(p, DataCapabilityPart) and (not isinstance(p, LocalDatePart) or p is current_date)))
               and p not in kept]
    if missing:
        boundary = next(i for i, m in enumerate(reduced) if any(isinstance(p, CompactionPart) for p in m.parts))
        return [*reduced[:boundary + 1], ModelRequest(parts=missing), *reduced[boundary + 1:]]
    return reduced


class ContextCompaction(AbstractCapability):
    def __init__(self, choice: ModelOption, session_id: str, view: list[ModelMessage] | None = None):
        self.choice = choice
        self.session_id = session_id
        self.view = view or []
        self.stats: CompactionStats | None = None
        self.trace = None
        self.staged = []
        self._retry_step: tuple[str | None, int] | None = None
        self._prepared: list[ModelMessage] | None = None

    def project(self, raw):
        if self.view:
            anchor = self.view[-1]
            for index in reversed(range(len(raw))):
                m = raw[index]
                if isinstance(m, ModelResponse) and (m.timestamp, m.run_id) == (anchor.timestamp, anchor.run_id):
                    return [*self.view, *raw[index + 1:]]
        return list(raw)

    async def reduce(self, messages, model, trigger, *, params=None, settings=None, usage=None, transcript=None):
        if not messages:
            return messages
        window = self.choice.context_window or resolve_context_window(model) or DEFAULT_CONTEXT_WINDOW
        threshold = min(int(window * .8), window - ((settings or {}).get("max_tokens") or 0))
        last = next((i for i in reversed(range(len(messages)))
                     if isinstance(messages[i], ModelResponse) and messages[i].usage.input_tokens), -1)
        before = (estimate_context_tokens(messages, model_request_parameters=params)
                  + (image_count(messages[last + 1:]) * 1024 if self.choice.supports_images else 0))
        if trigger == "auto" and before < threshold:
            return messages
        event = self.trace.start("compaction", {"auto": "自动压缩", "manual": "手动压缩", "overflow": "超窗压缩"}[trigger],
                                 data={"trigger": trigger, "before_tokens": before, "threshold": threshold}) if self.trace else None
        try:
            reduced = await self._reduce(messages, model, trigger, params, usage, window, threshold, before, transcript)
        except BaseException as exc:
            if event:
                event.finish(failure_status(exc), error=error_info(exc))
            raise
        if event:
            if reduced is messages:
                event.finish("unchanged")
            else:
                event.header["checkpoint"] = "pending"
                event.finish(output={**self.stats.model_dump(mode="json"), "summary": next(
                    (p.content for m in reduced for p in m.parts if isinstance(p, CompactionPart)), None)})
                self.staged.append(event)
        return reduced

    def settle(self, saved):
        for event in self.staged:
            event.header["checkpoint"] = "saved" if saved else "discarded"
            event.write()
        self.staged.clear()

    async def _reduce(self, messages, model, trigger, params, usage, window, threshold, before, transcript):
        # Manual invocation also works below pressure. Keep roughly the newest fifth
        # of a short conversation, or 16% of the window for a long one.
        def estimated(values):
            return estimate_token_count(values) + (image_count(values) * 1024 if self.choice.supports_images else 0)

        size = estimated(messages)
        cutoff = _tail_start(messages, window, .08 if trigger == "overflow" else .16,
                             supports_images=self.choice.supports_images)
        if trigger == "manual":
            last_user = next((i for i in reversed(range(len(messages))) if isinstance(messages[i], ModelRequest)
                              and any(isinstance(p, UserPromptPart) for p in messages[i].parts)), 0)
            cutoff = min(cutoff, last_user)
        if cutoff <= 0:
            return messages
        reduced, keep = _prune(messages, cutoff, transcript if transcript is not None else messages,
                               min(window // 100, 1024))
        pruned_size = estimated(reduced)
        needs_summary = trigger != "auto" or before - (size - pruned_size) >= threshold
        if needs_summary and any(isinstance(m, ModelResponse) for m in reduced[:len(reduced) - keep]):
            strategy = SummarizingCompaction(keep_messages=keep, preserve_first_user_message=False,
                                             tool_return_max_chars=4096,
                                             summarization_capabilities=[self.trace.child("压缩摘要")] if self.trace else [],
                                             model_settings={"max_tokens": max(1, min(4096, window // 12))})
            # compact_now 的内部 Agent 有独立请求额度，不能继承长任务已经消耗的请求数。
            summary_usage = RunUsage()
            try:
                summary = await compact_now(strategy, reduced, model=model, focus=SUMMARY_FOCUS,
                                            usage=summary_usage, conversation_id=self.session_id)
            except (ModelAPIError, UnexpectedModelBehavior):
                if trigger != "auto":
                    raise
            else:
                if summary != reduced:
                    summary = _carry_events_and_prompt(reduced, summary)
                    if estimated(summary) < pruned_size:
                        reduced = summary
            finally:
                if usage is not None:
                    usage.incr(summary_usage)
        reclaimed = size - estimated(reduced)
        if reclaimed <= 0 and reduced != messages:
            # The generic estimator omits capability frames, including all the UUIDs
            # in them. Folding short receipts can save space on the wire alone.
            reclaimed = (estimate_token_count(render_capability_parts(messages))
                         - estimate_token_count(render_capability_parts(reduced)))
        if reclaimed <= 0:
            return messages
        # Earlier provider usage measured the uncompressed prefix. The first actual
        # response to this view supplies a fresh measurement on the next request.
        reduced = [replace(m, usage=RequestUsage()) if isinstance(m, ModelResponse) else m for m in reduced]
        after = (estimate_context_tokens(reduced, model_request_parameters=params)
                 + (image_count(reduced) * 1024 if self.choice.supports_images else 0))
        # Calibrate with the provider when it reported additional request overhead
        # or tokenized the old text more densely/sparsely than the estimator.
        after = (after + before - size if before >= size else round(before * after / max(size, 1)))
        self.stats = CompactionStats(at=datetime.now(UTC), trigger=trigger, before_tokens=before,
                                     after_tokens=max(0, min(after, before)))
        return reduced

    async def prepare_model_request(self, ctx, request_context):
        messages = self.project(request_context.messages)
        trigger = "overflow" if self._retry_step == (ctx.run_id, ctx.run_step) else "auto"
        if trigger == "overflow" and self._prepared is not None:
            messages = self._prepared
        reduced = await self.reduce(messages, request_context.model, trigger, params=request_context.model_request_parameters,
                                    settings=request_context.model_settings, usage=ctx.usage, transcript=request_context.messages)
        if trigger == "overflow" and reduced is messages:
            raise ContextWindowFull()
        self._prepared = reduced if self.stats else None
        return replace(request_context, messages=reduced)

    async def after_model_request(self, ctx, *, request_context, response):
        if self._prepared is not None:
            self.view = [*self._prepared, response]
        return response

    async def on_model_request_error(self, ctx, *, request_context, error):
        overflow = isinstance(error, ModelContextWindowExceededError) or (
            isinstance(error, ModelHTTPError) and error.status_code in (400, 413, 422)
            and any(hint in str(error.body).lower() for hint in ("context_length_exceeded", "maximum context length")))
        if overflow:
            if self._retry_step == (ctx.run_id, ctx.run_step):
                raise ContextWindowFull() from error
            self._retry_step = (ctx.run_id, ctx.run_step)
            raise RetryModelRequest() from error
        raise error
