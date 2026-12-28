"""在独立的请求视图内压缩历史，原始聊天记录只追加。"""
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import (
    AgentRunError, ModelAPIError, RetryModelRequest, UnexpectedModelBehavior,
)
from pydantic_ai.messages import (
    CompactionPart, DataCapabilityPart, ModelMessage, ModelRequest, ModelResponse, ToolReturnPart, UserPromptPart,
)
from pydantic_ai.models import Model, ModelRequestContext, ModelRequestParameters, render_capability_parts
from pydantic_ai.settings import ModelSettings
from pydantic_ai.tools import RunContext
from pydantic_ai.usage import RequestUsage, RunUsage
from pydantic_ai_harness.compaction import (
    DEFAULT_CONTEXT_WINDOW, estimate_context_tokens,
    estimate_message_tokens, estimate_token_count, resolve_context_window,
)

from ..chat.jobs import TaskEvent
from ..models.catalog import ModelOption
from .task_history import TaskOverview, bounded_task_history
from .policy import LocalDatePart
from .image_budget import INDEX_KEY, OFFLOAD_KEY, VISIBLE_KEY, saved_offloads
from .images import ImageContext, ImageProjection, ImageSelection, image_count
from .summary import Summary, context_overflow, safe_cutoff, summarize
from .trajectory import RunTrace, TraceRecord, error_info, failure_status


class ContextWindowFull(AgentRunError):
    def __init__(self):
        super().__init__("当前请求超过模型的上下文窗口。请缩短提问或选择窗口更大的模型。")


class CompactionStats(BaseModel):
    at: datetime
    trigger: Literal["auto", "overflow", "manual"]
    before_tokens: int
    after_tokens: int


def _prune(
    messages: list[ModelMessage],
    cutoff: int,
    transcript: list[ModelMessage],
    task_budget: int,
) -> tuple[list[ModelMessage], int]:
    """仅精简已知工具输出和旧通知，删除空请求时同步调整尾部长度。

    Args:
        messages: 当前压缩视图。
        cutoff: 受保护尾部的起始位置。
        transcript: 用于确认哪些任务已经获得回答的原始历史。
        task_budget: 已回答任务允许占用的估算 token 数。
    """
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


def _tail_start(
    messages: list[ModelMessage], window: int, fraction: float, *, supports_images: bool = False,
) -> int:
    """按预算从尾部选取整条消息，至少保留最后一条。

    Args:
        messages: 已将不可见图片替换成文字的计量视图。
        window: 模型上下文窗口。
        fraction: 希望保留的近期消息比例。
        supports_images: 是否为尚无上游用量的图片预留预算。
    """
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


def _carry_events_and_prompt(original: list[ModelMessage], reduced: list[ModelMessage]) -> list[ModelMessage]:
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


def _priced_history(
    messages: list[ModelMessage],
    projection: ImageProjection,
) -> tuple[list[ModelMessage], int]:
    """将不可见图片按文字计价。旧输入发生变化时丢弃已经过时的用量锚点。

    Args:
        messages: 仍含引用的历史。
        projection: 本次选图结果，原始图像数据不参与文本估算。
    """
    priced = projection.priced(messages)
    last = next((i for i in reversed(range(len(priced)))
                 if isinstance(priced[i], ModelResponse) and priced[i].usage.input_tokens), -1)
    if last >= 0:
        anchor = priced[last]
        previous = (anchor.metadata or {}).get(VISIBLE_KEY)
        retained = image_count(priced[:last])
        # 以前计过费的图片可能已经被卸载、删除，或在切回视觉模型时重新可见。
        if ((previous is not None and previous != projection.visible[:retained])
                or (previous is None and projection.placeholders and priced[:last] != messages[:last])):
            priced = _without_usage(priced)
            last = -1
    return priced, last


def _without_usage(messages: list[ModelMessage]) -> list[ModelMessage]:
    return [replace(m, usage=RequestUsage()) if isinstance(m, ModelResponse) else m for m in messages]


@dataclass
class _RequestBudget:
    """一次压缩评估的输入，不能跨请求复用其中的图片字节。

    Args:
        selection: 既有卸载决定与本次读图结果。
        projection: 未进行文字压缩时会发出的请求。
        priced: 用于选取压缩区段的计量视图。
        window: 上下文窗口大小。
        threshold: 自动压缩触发值。
        before: 压缩前的估算用量。
    """

    selection: ImageSelection
    projection: ImageProjection
    priced: list[ModelMessage]
    window: int
    threshold: int
    before: int


class ContextCompaction(AbstractCapability):
    """在选图、摘要和正式回复之间共享同一份历史，按事务确认检查点。

    Args:
        choice: 当前选中的模型、视觉能力和窗口。
        session_id: 用于保存检查点和关联摘要请求的会话 ID。
        view: 最近一次已提交的压缩视图，末尾是对应原始响应的锚点。
        images: 本会话的图片读取器。纯文本的独立调用可省略。
    """

    def __init__(
        self,
        choice: ModelOption,
        session_id: str,
        view: list[ModelMessage] | None = None,
        *,
        images: ImageContext | None = None,
    ) -> None:
        self.choice = choice
        self.session_id = session_id
        self.view = view or []
        self.images = images
        self.stats: CompactionStats | None = None
        self.trace: RunTrace | None = None
        self.staged: list[TraceRecord] = []
        self._retry_step: tuple[str | None, int] | None = None
        self._prepared_step: tuple[str | None, int] | None = None
        self._overflow_pending = False
        self._prepared: list[ModelMessage] | None = None
        self._projection: ImageProjection | None = None
        self._summary_delta: dict[str, str] = {}

    def project(self, raw: Sequence[ModelMessage]) -> list[ModelMessage]:
        if self.view:
            anchor = self.view[-1]
            for index in reversed(range(len(raw))):
                m = raw[index]
                if isinstance(m, ModelResponse) and (m.timestamp, m.run_id) == (anchor.timestamp, anchor.run_id):
                    return [*self.view, *raw[index + 1:]]
        return list(raw)

    async def reduce(
        self,
        messages: list[ModelMessage],
        model: Model,
        trigger: str,
        *,
        params: ModelRequestParameters | None = None,
        settings: ModelSettings | None = None,
        usage: RunUsage | None = None,
        transcript: list[ModelMessage] | None = None,
    ) -> list[ModelMessage]:
        """判定是否需要文字压缩，返回可保存的引用视图。像素只进入本次模型请求。

        Args:
            messages: 应用上次压缩检查点后的历史。
            model: 摘要使用的模型。
            trigger: 自动、手动或超窗恢复。
            params: 正式请求的指令和工具声明。
            settings: 用于预留输出空间的请求设置。
            usage: 当前 Agent 需汇总的实际用量。
            transcript: 未经压缩的原始历史，包含各次已提交的图片决定。
        """
        self._projection = None
        self._summary_delta = {}
        if not messages:
            return messages
        raw = messages if transcript is None else transcript
        selection = ImageSelection.from_history(messages, raw)
        projection = await self.images.project(messages, selection=selection) if self.images else ImageProjection(messages)
        self._projection = projection
        priced, last = _priced_history(messages, projection)
        window = self.choice.context_window or resolve_context_window(model) or DEFAULT_CONTEXT_WINDOW
        threshold = min(int(window * .8), window - ((settings or {}).get("max_tokens") or 0))
        before = (estimate_context_tokens(priced, model_request_parameters=params)
                  + (image_count(priced[last + 1:]) * 1024 if self.choice.supports_images else 0))
        if trigger == "auto" and before < threshold:
            return messages
        event = self.trace.start(
            "compaction", {"auto": "自动压缩", "manual": "手动压缩", "overflow": "超窗压缩"}[trigger],
            data={"trigger": trigger, "before_tokens": before, "threshold": threshold},
        ) if self.trace else None
        try:
            budget = _RequestBudget(selection, projection, priced, window, threshold, before)
            reduced = await self._reduce(messages, model, trigger, params, usage, raw, budget)
        except BaseException as exc:
            if event:
                event.finish(failure_status(exc), error=error_info(exc))
            raise
        if event:
            if reduced is messages:
                event.finish("unchanged")
            else:
                assert self.stats is not None
                event.header["checkpoint"] = "pending"
                event.finish(output={**self.stats.model_dump(mode="json"), "summary": next(
                    (p.content for m in reduced for p in m.parts if isinstance(p, CompactionPart)), None)})
                self.staged.append(event)
        return reduced

    def _stage_images(self, event: TraceRecord | None) -> None:
        if event:
            event.header["checkpoint"] = "pending"
            event.write()
            self.staged.append(event)

    def settle(self, saved: bool) -> None:
        for event in self.staged:
            event.header["checkpoint"] = "saved" if saved else "discarded"
            event.write()
        self.staged.clear()
        self._projection = None

    async def _reduce(
        self,
        messages: list[ModelMessage],
        model: Model,
        trigger: str,
        params: ModelRequestParameters | None,
        usage: RunUsage | None,
        transcript: list[ModelMessage],
        budget: _RequestBudget,
    ) -> list[ModelMessage]:
        """优先精简工具输出，必要时才用文字检查点替换旧区段。

        Args:
            messages: 当前可恢复的消息视图。
            model: 摘要模型。
            trigger: 压缩触发方式。
            params: 正式请求可复用的指令和工具参数。
            usage: 用于汇总摘要消耗的用量。
            transcript: 原始任务和消息记录。
            budget: 本步的计量依据、选图结果与容量限制。
        """
        def estimated(values: list[ModelMessage]) -> int:
            return estimate_token_count(values) + (image_count(values) * 1024 if self.choice.supports_images else 0)

        window, before = budget.window, budget.before
        projection, priced, selection = budget.projection, budget.priced, budget.selection
        size = estimated(priced)
        cutoff = _tail_start(priced, window, .08 if trigger == "overflow" else .16,
                             supports_images=self.choice.supports_images)
        if trigger == "manual":
            last_user = next((i for i in reversed(range(len(messages))) if isinstance(messages[i], ModelRequest)
                              and any(isinstance(p, UserPromptPart) for p in messages[i].parts)), 0)
            cutoff = min(cutoff, last_user)
        cutoff = safe_cutoff(messages, cutoff)
        if cutoff <= 0:
            return messages
        reduced, keep = _prune(messages, cutoff, transcript, min(window // 100, 1024))
        pruned_size = estimated(projection.priced(reduced))
        needs_summary = trigger != "auto" or before - (size - pruned_size) >= budget.threshold
        prefix, tail = reduced[:len(reduced) - keep], reduced[len(reduced) - keep:]
        chosen: Summary | None = None
        if needs_summary and any(isinstance(m, ModelResponse) for m in prefix):
            summary_usage = RunUsage()
            try:
                candidate = await summarize(
                    prefix, model, params=params, images=self.images, selection=selection,
                    trace=self.trace.child("压缩摘要") if self.trace else None, session_id=self.session_id,
                    max_tokens=max(1, min(4096, window // 12)), usage=summary_usage,
                )
            except (ModelAPIError, UnexpectedModelBehavior):
                if trigger != "auto":
                    raise
            else:
                # 原文留在会话中。摘要只存文字及选择记录，近期消息仍携带原始引用。
                decisions = {**saved_offloads(prefix), **candidate.delta}
                metadata: dict[str, object] = {}
                if decisions:
                    metadata[OFFLOAD_KEY] = decisions
                if candidate.image_ids:
                    metadata[INDEX_KEY] = candidate.image_ids
                checkpoint = ModelRequest(parts=[CompactionPart(content=candidate.text)], metadata=metadata or None)
                summary = _carry_events_and_prompt(reduced, [checkpoint, *tail])
                if estimated(projection.priced(summary)) < pruned_size:
                    reduced, chosen = summary, candidate
            finally:
                if usage is not None:
                    usage.incr(summary_usage)

        # 压缩可能让原本将超限的旧图片退出输入，按最终选区重新定预算。
        final = projection
        if self.images and (chosen or reduced != messages):
            if chosen:
                selection.previous.update(chosen.delta)
            final = await self.images.project(reduced, selection=selection)
        final_priced = final.priced(reduced)
        reclaimed = size - estimated(final_priced)
        if reclaimed <= 0 and reduced != messages:
            reclaimed = (estimated(render_capability_parts(priced))
                         - estimated(render_capability_parts(final_priced)))
        if reclaimed <= 0:
            return messages
        if chosen and chosen.delta:
            self._summary_delta = chosen.delta
            self._stage_images(chosen.event)
        self._projection = final
        reduced = _without_usage(reduced)
        after = (estimate_context_tokens(_without_usage(final_priced), model_request_parameters=params)
                 + (image_count(final_priced) * 1024 if self.choice.supports_images else 0))
        after = (after + before - size if before >= size else round(before * after / max(size, 1)))
        self.stats = CompactionStats(at=datetime.now(UTC), trigger=trigger, before_tokens=before,
                                     after_tokens=max(0, min(after, before)))
        return reduced

    async def prepare_model_request(
        self, ctx: RunContext[None], request_context: ModelRequestContext,
    ) -> ModelRequestContext:
        """重试复用同一步已生成的摘要，仍重新鉴权图片。只有超窗时再次压缩。

        Args:
            ctx: SDK 当前运行和模型步骤。
            request_context: 当前模型、原始历史与工具参数。
        """
        step = (ctx.run_id, ctx.run_step)
        raw = request_context.messages
        overflow = self._overflow_pending and self._retry_step == step
        self._overflow_pending = False
        cached = self._prepared if step == self._prepared_step else None
        if cached is not None and not overflow:
            reduced = cached
            if self.images:
                self._projection = await self.images.project(
                    reduced, selection=ImageSelection.from_history(reduced, raw),
                )
        else:
            messages = cached if cached is not None else self.project(raw)
            earlier = self._summary_delta if cached is not None else {}
            reduced = await self.reduce(
                messages, request_context.model, "overflow" if overflow else "auto",
                params=request_context.model_request_parameters, settings=request_context.model_settings,
                usage=ctx.usage, transcript=raw,
            )
            if overflow and reduced is messages:
                raise ContextWindowFull()
            self._summary_delta = {**earlier, **self._summary_delta}
        self._prepared_step = step
        self._prepared = reduced if self.stats else None
        if self.trace:
            self.trace.image_budget = self._projection.budget if self._projection else None
        wire = self._projection.messages if self.images and self._projection else reduced
        return replace(request_context, messages=wire)

    async def after_model_request(
        self, ctx: RunContext[None], *, request_context: ModelRequestContext, response: ModelResponse,
    ) -> ModelResponse:
        if self._projection:
            self._projection.annotate(response)
            if self._projection.delta and self.trace and response.state == "complete":
                self._stage_images(self.trace.model_call)
            self._projection = None
        if self._summary_delta and response.state == "complete":
            # 运行检查点只收录原始轮次后缀。随本步回执带上已采用的摘要决定，
            # 即使后续工具中断，继续回答也不会把刚卸载的图自动装回去。
            metadata = dict(response.metadata or {})
            metadata[OFFLOAD_KEY] = {**self._summary_delta, **metadata.get(OFFLOAD_KEY, {})}
            response.metadata = metadata
        if self._prepared is not None and response.state == "complete":
            self.view = [*self._prepared, response]
            self._prepared_step = None
        return response

    async def on_model_request_error(
        self, ctx: RunContext[None], *, request_context: ModelRequestContext, error: Exception,
    ) -> ModelResponse:
        self._projection = None
        if context_overflow(error):
            if self._retry_step == (ctx.run_id, ctx.run_step):
                raise ContextWindowFull() from error
            self._retry_step = (ctx.run_id, ctx.run_step)
            self._overflow_pending = True
            raise RetryModelRequest() from error
        raise error
