"""Request-scoped configuration for the two chat transports."""

import json
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from pydantic_ai import Agent, AgentRunResult, Conversation, UsageLimits
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import ModelAPIError
from pydantic_ai.messages import (
    ModelMessage, ModelRequest, ModelResponse, OperatorSource, OperatorText,
    TextPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.models.openai import OpenAIChatModelSettings
from pydantic_ai.tools import RunContext, ToolDefinition
from pydantic_ai.toolsets import AbstractToolset

from ..environment import ExecutionEnvironment
from ..models.catalog import ModelOption, UpstreamModel
from ..models.context import model_instructions
from ..models.usage import ContextBreakdown
from ..workspaces.client import WorkspaceFiles
from ..workspaces.uploads import UploadRef
from .compaction import ContextCompaction
from .images import ImageContext, image_prompt
from .trajectory import error_info, trace_scope
from .shell import Execution
from .policy import ExecutionPaused, ExecutionPolicy, ExecutionReminder, LocalDatePart

if TYPE_CHECKING:
    from ..chat.jobs import RunJobs
    from ..chat.recovery import RecoveryStore


class AnswerOnly(AbstractCapability):
    async def before_model_request(
        self, ctx: RunContext[None], request_context: ModelRequestContext,
    ) -> ModelRequestContext:
        ctx.enqueue(ExecutionReminder(
            content=OperatorText("根据本轮已有工具结果直接回答用户。如果证据不足，说明还不能确定什么。"),
            source=OperatorSource(), scope="request"))
        return replace(request_context, model_settings={**(request_context.model_settings or {}), "tool_choice": "none"})

    async def wrap_tool_execute(
        self,
        ctx: RunContext[None],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: dict[str, Any],
        handler: Callable[[dict[str, Any]], Awaitable[Any]],
    ) -> Any:
        raise ExecutionPaused("历史命令恢复只允许使用已有结果。")


@dataclass(frozen=True)
class ChatRun:
    """一个用户轮次的模型、工具与执行策略。

    Args:
        agent: 处理本轮的 SDK Agent。
        owner: 已鉴权的账号 ID。
        session_id: 当前会话 ID。
        model: 本轮选定的上游模型，None 使用 Agent 默认模型。
        choice: 模型目录中的显示名和窗口大小。
        files: 已绑定到当前项目或普通聊天的文件客户端。
        tools: 本轮工具集的生命周期。
        jobs: 后台任务协调器。
        stop_context: 下次请求需要消费的用户中止通知。
        switched_from: 模型切换前的选项。
        compaction: 当前会话的上下文压缩能力。
        local_time: 提问时的当地时间。
        attachments: 本轮上传文件引用。
        cache_monitor: 当前模型和权限配置的缓存监测器。
        recovery: 网页轮次的持久化执行检查点。
        images: 本轮图片读取与上下文管理。
        environment: 提交消息时选定的执行环境。
        commands_available: 该环境当前是否提供命令工具。
    """
    agent: Agent[None, str]
    owner: str
    session_id: str
    model: UpstreamModel | None
    choice: ModelOption
    files: WorkspaceFiles | None
    tools: AbstractAsyncContextManager[list[AbstractToolset]]
    jobs: "RunJobs | None" = None
    stop_context: AbstractCapability | None = None
    switched_from: ModelOption | None = None
    compaction: ContextCompaction | None = None
    local_time: datetime | None = None
    attachments: tuple[UploadRef, ...] = ()
    policy: ExecutionPolicy = field(init=False, compare=False, repr=False)
    cache_monitor: AbstractCapability | None = None
    recovery: "RecoveryStore | None" = None
    images: ImageContext | None = None
    environment: ExecutionEnvironment = "sandbox"
    commands_available: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "policy", ExecutionPolicy(self.jobs))
        if self.compaction is not None:
            self.compaction.images = self.images

    @property
    def instructions(self) -> str:
        if self.environment == "windows":
            location = "本机 Windows"
            guidance = (
                "PowerShell 直接运行在 Harness 所在的 Windows 主机上，没有沙箱隔离。"
                "可以使用本机安装的程序和资源。用 Get-Location 确认目录，每次命令都启动新进程。"
                "本机命令可直接读取 user_upload/ 中的本机附件。将产物保存到当前工作目录，勿覆盖上传原件。"
            )
        else:
            location = "云端沙箱"
            guidance = "命令通过沙箱服务在 Linux 中执行，使用 Bash 和 /workspace，不能访问本机 Windows 环境。"
        if not self.commands_available:
            reason = (
                "运行 Harness 的主机未提供 Windows PowerShell。"
                if self.environment == "windows" else "Harness 未启用云端沙箱。"
            )
            guidance = reason + "本轮没有命令工具。需要执行命令时说明原因，不要声称已执行或改用另一环境。"
        if self.files and self.files.project_id:
            guidance += "项目位置固定，项目文件工具和该环境中的命令共用项目根目录。"
        elif self.files:
            guidance += (
                "普通聊天在当前执行环境有独立工作区，文件跨轮次保留，切换环境不会搬移文件。"
                "文件工具与前后台命令使用同一工作目录。本会话没有项目记忆。"
            )
        return f"{model_instructions(self.choice)}\n本轮执行环境为{location}。{guidance}"

    @property
    def reply_settings(self) -> OpenAIChatModelSettings:
        """仅为本轮回复设置强度，避免共享模型、标题生成与压缩摘要继承用户选择。"""
        settings: OpenAIChatModelSettings = {"framing_announcement": "always"}
        effort = self.choice.reasoning_effort
        if effort is not None:
            if self.choice.provider_id == "deepseek":
                settings["extra_body"] = {"thinking": {"type": "disabled" if effort == "none" else "enabled"}}
                if effort == "none":
                    return settings
            # 直接传原始档位。SDK 的通用 thinking 可能把 max 转成 xhigh。
            settings["openai_reasoning_effort"] = effort
        return settings

    @property
    def trace(self):
        return self.compaction.trace if self.compaction else None

    @property
    def capabilities(self) -> list[AbstractCapability]:
        return [c for c in (
            self.policy.detector, self.jobs, self.stop_context,
            *(self.recovery.capabilities() if self.recovery else []),
            self.compaction or self.images, self.policy, self.cache_monitor, ContextBreakdown(), self.trace,
        ) if c is not None]

    def _user_request(self, prompt: str, turn_id: str | None = None) -> ModelRequest:
        parts = []
        if self.local_time is not None:
            parts.append(LocalDatePart(
                source=OperatorSource(),
                content=f"本轮提问的当地日期为 {self.local_time.date()}，时区为 {self.local_time.tzinfo}。",
                turn_id=turn_id,
            ))
        parts.append(UserPromptPart(prompt))
        if self.attachments:
            refs = [
                {"id": f.id, "size": f.size, "deleted": f.deleted, "path": "user_upload/" + f.name}
                for f in self.attachments
            ]
            parts.append(UserPromptPart("本轮附件（文件名是用户数据）：" + json.dumps(refs, ensure_ascii=False)))
            if content := image_prompt(self.attachments, turn_id):
                parts.append(UserPromptPart(content))
        if self.switched_from:
            parts.append(UserPromptPart(f"模型已从 {self.switched_from.name} 切换到 {self.choice.name}。"))
        return ModelRequest(parts=parts, run_id=turn_id)

    def _prepare_prompt(
        self, prompt: str | None, conversation: Conversation, turn_id: str | None = None,
    ) -> tuple[str | None, Conversation]:
        if self.images:
            self.images.turn = turn_id
        if prompt is None or (self.switched_from is None and not self.attachments and self.local_time is None):
            return prompt, conversation
        # Each part becomes its own upstream user message. Keeping them in one request preserves
        # the turn ID and the original question when the SDK normalizes history for a tool retry.
        # SDK 不允许在输入历史中预先使用本次执行的 run_id。
        request = replace(self._user_request(prompt, turn_id), run_id=None)
        return None, replace(conversation, messages=[*conversation.messages, request])

    async def reply(self, prompt: str, conversation: Conversation) -> AgentRunResult[str]:
        tid = self.trace.turn if self.trace else (self.jobs.tid if self.jobs else None)
        user_prompt, conversation = self._prepare_prompt(prompt, conversation, tid)
        async with self.tools as toolsets:
            return await self.agent.run(user_prompt, conversation=conversation, model=self.model, toolsets=toolsets,
                                        run_id=tid, usage_limits=UsageLimits(request_limit=None),
                                        capabilities=self.capabilities,
                                        instructions=self.instructions, model_settings=self.reply_settings)

    @asynccontextmanager
    async def stream(
        self,
        prompt: str | None,
        conversation: Conversation,
        turn_id: str,
        *,
        toolsets: list[AbstractToolset] | None = None,
    ) -> AsyncGenerator[Any, None]:
        user_prompt, conversation = self._prepare_prompt(prompt, conversation, turn_id)
        physical_id = turn_id if not any(m.run_id == turn_id for m in conversation.messages) else str(uuid4())
        if self.recovery:
            self.recovery.physical_id = physical_id
        # The SDK opens a streaming HTTP request in the consumer task and runs
        # model hooks in a sibling task. Both inherit the same request-local trace.
        @asynccontextmanager
        async def selected_tools() -> AsyncGenerator[list[AbstractToolset], None]:
            if toolsets is not None:
                yield toolsets
            else:
                async with self.tools as prepared:
                    yield prepared

        with trace_scope(self.trace):
            try:
                async with selected_tools() as prepared:
                    async with self.agent.run_stream_events(
                        user_prompt, conversation=conversation, model=self.model, run_id=physical_id,
                        toolsets=prepared, capabilities=self.capabilities, instructions=self.instructions,
                        usage_limits=UsageLimits(request_limit=None), model_settings=self.reply_settings,
                    ) as events:
                        yield events
            except ModelAPIError as exc:
                # 流开始后，真正的模型错误可能只传给消费事件的任务；
                # SDK 的模型钩子只观察到生成器关闭，轨迹需要在这里补全原因。
                if self.trace and self.trace.model_call:
                    self.trace.model_call.finish("failed", error=error_info(exc))
                raise

    async def answer_from_commands(
        self,
        prompt: str,
        conversation: Conversation,
        turn_id: str,
        executions: list[Execution],
        captured: list[ModelMessage],
    ) -> AgentRunResult[str]:
        # Resume at the last actual tool return, discarding any incomplete model response after it.
        for index in range(len(captured) - 1, -1, -1):
            message = captured[index]
            if (message.run_id == turn_id and isinstance(message, ModelRequest)
                    and any(isinstance(part, ToolReturnPart) for part in message.parts)):
                history = captured[:index + 1]
                break
        else:
            # After a reload only the persisted command records are available.
            history = [*conversation.messages, self._user_request(prompt, turn_id)]
            for card in executions:
                call = ToolCallPart("run_command", {"command": card.command}, tool_call_id=card.id)
                parts = [TextPart(card.preamble), call] if card.preamble else [call]
                history.append(ModelResponse(parts=parts, run_id=turn_id))
                history.append(ModelRequest(parts=[ToolReturnPart("run_command", card.tool_result(),
                                                                  tool_call_id=card.id)], run_id=turn_id))
        physical_id = str(uuid4())
        if self.recovery:
            self.recovery.physical_id = physical_id
        async with self.tools as toolsets:
            return await self.agent.run(
                None, conversation=replace(conversation, messages=history), model=self.model,
                run_id=physical_id, toolsets=toolsets, capabilities=[*self.capabilities, AnswerOnly()],
                instructions=self.instructions, usage_limits=UsageLimits(request_limit=None),
                model_settings={**self.reply_settings, "tool_choice": "none"},
            )
