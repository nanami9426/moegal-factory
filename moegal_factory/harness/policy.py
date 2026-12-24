"""Bound failures and unproductive loops, not the number of productive steps."""

import asyncio
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import (
    ModelAPIError, ModelAuthenticationError, ModelConnectionError, ModelContextWindowExceededError, ModelHTTPError,
    ModelNotFoundError, ModelQuotaExceededError, ModelRequestRejectedError, ModelRequestTimeout, ModelRetry,
    RetryModelRequest, UnexpectedModelBehavior,
)
from pydantic_ai.messages import DataCapabilityPart, InstructionCapabilityPart, ModelMessage, ModelRequest, OperatorSource, OperatorText
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.messages import ModelResponse
from pydantic_ai.tools import RunContext
from pydantic_ai_harness import DetectLoops, WarnOnCacheBusts
from pydantic_ai_harness.detect_loops import DetectedLoop, LoopDetectedError
from typing import TYPE_CHECKING

from ..environment import ExecutionEnvironment

if TYPE_CHECKING:
    from ..chat.jobs import RunJobs


class ExecutionPaused(RuntimeError):
    """The run needs a deliberate continuation, not another automatic attempt."""


@dataclass(kw_only=True)
class ExecutionReminder(InstructionCapabilityPart, namespace="moegal", name="execution_reminder"):
    """An append-only runtime instruction for the current conversation."""


@dataclass(kw_only=True)
class TaskWaitPart(InstructionCapabilityPart, namespace="moegal", name="task_wait"):
    """A request-local instruction to yield while an active job settles."""


@dataclass(kw_only=True)
class LocalDatePart(DataCapabilityPart[str], namespace="moegal", tag="local_date"):
    """The current question's date, kept in history rather than static instructions."""

    turn_id: str | None = None  # 仅用于恢复，不渲染到上游。


def turn_suffix(
    messages: Sequence[ModelMessage], logical: str, physical: str,
) -> list[ModelMessage]:
    """提取未提交轮次的消息，并保留 SDK 规范化时可能丢失的轮次归属。"""
    start = next((i for i, message in enumerate(messages)
                  if message.run_id in (logical, physical)
                  or (message.metadata or {}).get("moegal_turn_id") == logical
                  or (isinstance(message, ModelRequest) and any(
                      isinstance(p, LocalDatePart) and p.turn_id == logical for p in message.parts
                  ))), None)
    if start is None:
        return []
    return [
        replace(message, run_id=message.run_id or physical,
                metadata={**(message.metadata or {}), "moegal_turn_id": logical})
        for message in messages[start:]
    ]

def model_quota_error(error: BaseException) -> bool:
    """仅在上游明确报告欠费或额度耗尽时归类为计费问题。"""
    return isinstance(error, ModelQuotaExceededError) or (
        isinstance(error, ModelHTTPError) and error.status_code == 402)


def model_request_rejected(error: BaseException) -> bool:
    """识别请求本身不被接受的错误，将鉴权、模型下线和超窗交给各自的处理路径。

    Args:
        error: SDK 校验或上游请求抛出的异常。
    """
    if model_quota_error(error) or isinstance(
        error, (ModelAuthenticationError, ModelNotFoundError, ModelContextWindowExceededError)
    ):
        return False
    # Responses 在 HTTP 200 的失败事件中可能只提供错误码，SDK 没有对应的 HTTP 状态。
    return isinstance(error, ModelRequestRejectedError) or (
        isinstance(error, ModelAPIError) and not isinstance(error, ModelHTTPError)
        and "invalid_request_error" in (error.provider_error_code, error.provider_error_type)
    )


def transient_model_error(error: BaseException) -> bool:
    if model_quota_error(error):
        return False
    return isinstance(error, (ModelConnectionError, ModelRequestTimeout, UnexpectedModelBehavior)) or (
        isinstance(error, ModelHTTPError) and (error.status_code in (408, 429) or error.status_code >= 500))


class CacheMonitors:
    """按会话和当前模型/权限配置监测缓存，主动切换配置时重新建立基线。"""

    def __init__(self) -> None:
        self.monitors: OrderedDict[
            str, tuple[tuple[str, str, bool, bool, bool, ExecutionEnvironment], WarnOnCacheBusts]
        ] = OrderedDict()

    def for_run(
        self,
        session: str,
        model_id: str,
        model_name: str,
        project: bool,
        commands_available: bool,
        tasks: bool = False,
        environment: ExecutionEnvironment = "sandbox",
    ) -> WarnOnCacheBusts:
        identity = (model_id, model_name, project, commands_available, tasks, environment)
        prior = self.monitors.get(session)
        if prior is None or prior[0] != identity:
            prior = (identity, WarnOnCacheBusts())
            self.monitors[session] = prior
        self.monitors.move_to_end(session)
        if len(self.monitors) > 4096:
            self.monitors.popitem(last=False)
        return prior[1]

    def discard(self, session: str) -> None:
        self.monitors.pop(session, None)


class ExecutionPolicy(AbstractCapability):
    """有限重试模型步骤，工具或其他服务错误不自动重放。

    Args:
        jobs: 当前运行的后台任务协调器（没有可用执行器和历史任务时为 None）。
    """

    def __init__(self, jobs: "RunJobs | None" = None) -> None:
        self.jobs = jobs
        self.retries = 0
        self.warnings: dict[tuple[str, tuple[str, ...]], int] = {}
        self.steps = 0
        self.failed_model_step = False
        self.model_in_flight = False
        self.on_boundary: Callable[[], None] | None = None
        self.detector = DetectLoops(
            repeated_call_threshold=None, alternating_calls_threshold=None,
            repeated_result_threshold=3, stream_channels=("thinking",),
            action=self.on_loop,
        )

    async def on_loop(self, ctx: RunContext[None], loop: DetectedLoop) -> None:
        if self.jobs and self.jobs.waiting and set(loop.tool_names) <= {"get_task_result", "list_tasks"}:
            return
        signature = (loop.pattern, loop.fingerprints)
        if signature in self.warnings and self.steps - self.warnings[signature] <= 10:
            raise LoopDetectedError(loop)
        self.warnings[signature] = self.steps
        ctx.enqueue(ExecutionReminder(
            content=OperatorText("检测到重复且没有新结果的操作。请改变处理方式；如果确实无法继续，请说明阻碍。"),
            source=OperatorSource(), scope="conversation"))
        if loop.pattern.startswith("repeated_stream") or loop.pattern in ("repeated_thinking", "repeated_tool_args", "repeated_parallel_call"):
            raise ModelRetry("本次模型输出出现重复，请改变处理方式。")

    async def on_model_request_error(
        self,
        ctx: RunContext[None],
        *,
        request_context: ModelRequestContext,
        error: Exception,
    ) -> ModelResponse:
        if transient_model_error(error):
            self.failed_model_step = True
            if await self.retry():
                raise RetryModelRequest() from error
        raise error

    async def before_model_request(
        self, ctx: RunContext[None], request_context: ModelRequestContext,
    ) -> ModelRequestContext:
        self.model_in_flight = True
        self.steps += 1
        self.warnings = {key: step for key, step in self.warnings.items() if self.steps - step <= 10}
        if self.on_boundary is not None:
            self.on_boundary()
        return request_context

    async def retry(self) -> bool:
        if self.retries >= 2:
            return False
        self.retries += 1
        await asyncio.sleep(self.retries)
        return True

    async def after_model_request(
        self,
        ctx: RunContext[None],
        *,
        request_context: ModelRequestContext,
        response: ModelResponse,
    ) -> ModelResponse:
        if response.state == "complete":
            self.retries = 0
            self.failed_model_step = False
            self.model_in_flight = False
        return response
