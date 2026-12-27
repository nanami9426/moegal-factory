from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, StringConstraints, model_validator

from ..environment import ExecutionEnvironment
from ..jobs.executors import TaskStage
from ..workspaces.uploads import UploadRef

from ..harness.shell import Execution
from ..harness.web import WebCard
from ..harness.compaction import CompactionStats
from ..models.capabilities import Effort
from ..models.catalog import ModelOption
from ..models.usage import ContextUsage
from .task_search import JobState


class SessionSummary(BaseModel):
    session_id: UUID
    workspace_id: UUID | None = None
    last_execution_environment: ExecutionEnvironment = "sandbox"
    title: str
    updated_at: datetime
    title_pending: bool


class RenameSession(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80, pattern=r"^[^\r\n\x00]+$")]


class SessionList(BaseModel):
    sessions: list[SessionSummary]


class TaskSummary(BaseModel):
    """跨聊天任务目录。命令、日志和产物仅在打开所属会话时读取。"""

    id: UUID
    session_id: UUID
    workspace_id: UUID | None
    description: str
    state: JobState
    created: datetime
    progress: int | None
    cancel_requested: bool


class TaskNotice(BaseModel):
    at: datetime
    turn_id: str | None = None
    attempt: int = 1
    activity_index: int = 0
    text_offset: int = 0


class BackgroundTask(BaseModel):
    progress: int | None = Field(default=None, exclude_if=lambda value: value is None)
    stage: TaskStage | None = Field(default=None, exclude_if=lambda value: value is None)
    execution_environment: ExecutionEnvironment = "sandbox"
    kind: str = "shell"
    list_hidden: bool = False
    ended_by: Literal["user", "agent"] | None = None
    ended_by_user: bool = False
    notice: TaskNotice | None = None
    queued_at: float | None = None
    id: str
    command: str
    description: str
    state: JobState
    created: float
    queued: bool
    admitted: float | None
    started: float | None
    cancel_requested: bool
    result: dict | None


class ToolActivity(BaseModel):
    kind: Literal["command", "task", "web"]
    id: str
    preamble: str = ""


class ThinkingStep(BaseModel):
    kind: Literal["thinking"] = "thinking"
    text: str
    started_at: datetime | None = None


class TextStep(BaseModel):
    kind: Literal["text"] = "text"
    text: str


class ToolStep(BaseModel):
    kind: Literal["tool"] = "tool"
    name: str
    # 仅用于把并行工具的占位行替换成对应卡片，不输出参数或执行结果。
    call_id: str | None = Field(default=None, exclude=True)


class CardStep(BaseModel):
    kind: Literal["command", "task", "web"]
    id: str


TimelineStep = Annotated[ThinkingStep | TextStep | ToolStep | CardStep, Field(discriminator="kind")]


class Turn(BaseModel):
    execution_environment: ExecutionEnvironment = "sandbox"
    attachments: list[UploadRef] = Field(default_factory=list)
    activity: list[ToolActivity] = Field(default_factory=list)
    web_cards: list[WebCard] = Field(default_factory=list, exclude_if=lambda cards: not cards)
    task_update: bool = False
    waiting_for_tasks: bool = False
    waiting_task_ids: list[str] = Field(default_factory=list)
    resumable: bool = False
    tasks: list[BackgroundTask] = Field(default_factory=list)
    id: str
    user: str
    assistant: str
    thinking: str = ""
    timeline: list[TimelineStep] = Field(
        default_factory=list,
        exclude_if=lambda steps: not any(isinstance(step, ThinkingStep) for step in steps),
    )
    executions: list[Execution] = Field(default_factory=list)
    model: ModelOption
    switched_from: ModelOption | None = None
    status: Literal["streaming", "completed", "failed"] = "completed"
    attempt: int = 1
    created_at: datetime
    timezone: str = "UTC"
    sent_at: datetime | None = None
    thinking_started_at: datetime | None = None
    error: Literal[
        "generation_failed", "model_unavailable", "model_request_rejected", "context_window_full",
        "interrupted", "user_stopped",
        "loop_detected", "upstream_retry_exhausted", "upstream_quota_exceeded", "execution_paused",
    ] | None = None

    def append_text_step(self, text: str) -> None:
        """只合并紧邻的正文片段，以免把一段 Markdown 拆成多个渲染块。

        Args:
            text: 模型新增的正文片段。
        """
        last = self.timeline[-1] if self.timeline else None
        # 替换末项，保持已发起的快照和重试边界不会随新片段改变。
        if isinstance(last, TextStep):
            self.timeline[-1] = TextStep(text=last.text + text)
        else:
            self.timeline.append(TextStep(text=text))

    def append_thinking(self, text: str, *, start: bool, now: datetime) -> bool:
        """追加当前思考，返回是否需要通过快照通知客户端新段的开始。

        Args:
            text: 模型新增的可见思考文本。
            start: SDK 是否开始了新的思考部分。
            now: 接收片段的时间，用于新段计时。
        """
        last = self.timeline[-1] if self.timeline else None
        if not start and isinstance(last, ThinkingStep):
            self.timeline[-1] = ThinkingStep(text=last.text + text, started_at=last.started_at)
            self.thinking += text
            return False
        self.thinking_started_at = self.thinking_started_at or now
        self.timeline.append(ThinkingStep(text=text, started_at=now))
        self.thinking += ("\n\n" if self.thinking else "") + text
        return True

    def interrupt_tools(self) -> None:
        """中止或重启后，未收到结果的卡片不能继续显示为运行中。"""
        for card in (*self.executions, *self.web_cards):
            if card.status == "running":
                card.status = "interrupted"


class QueuedMessage(BaseModel):
    execution_environment: ExecutionEnvironment = "sandbox"
    attachments: list[UploadRef] = Field(default_factory=list)
    id: str
    user: str
    model: ModelOption
    timezone: str = "UTC"
    sent_at: datetime | None = None


class StopReceipt(BaseModel):
    id: str
    outcome: Literal["stopping", "stopped", "finished", "queue_cleared"]


class SessionDetail(SessionSummary):
    compaction_status: Literal["queued", "running", "completed", "unchanged", "failed"] | None = None
    last_compaction: CompactionStats | None = None
    context_usage: ContextUsage | None = None
    last_reply_model: ModelOption | None = None
    last_stop: StopReceipt | None = None
    queued_messages: list[QueuedMessage] = Field(default_factory=list)
    unattached_tasks: list[BackgroundTask] = Field(default_factory=list)
    tasks_pending: bool = False
    turns: list[Turn]

    @model_validator(mode="after")
    def track_user_environment(self) -> "SessionDetail":
        """详情和流式快照按最近的用户轮次归类，忽略后台任务的自动续答。"""
        for turn in reversed(self.turns):
            if not turn.task_update:
                self.last_execution_environment = turn.execution_environment
                break
        return self


class MessageInput(BaseModel):
    execution_environment: ExecutionEnvironment | None = None
    timezone: ZoneInfo = ZoneInfo("UTC")
    workspace_id: UUID | None = None
    message: Annotated[str, StringConstraints(strip_whitespace=True)] = ""
    attachment_ids: list[UUID] = Field(default_factory=list)
    model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] | None = None
    reasoning_effort: Effort | None = None

    @model_validator(mode="after")
    def validate_content(self):
        if not self.message and not self.attachment_ids:
            raise ValueError("请输入消息或选择文件。")
        if len(set(self.attachment_ids)) != len(self.attachment_ids):
            raise ValueError("附件重复。")
        return self


class TurnInput(MessageInput):
    create_session: bool = False
    attempt: int = Field(default=1, ge=1)


class ChatRequest(MessageInput):
    session_id: UUID | None = None


class CompactRequest(BaseModel):
    request_id: UUID
    model: str | None = None


class ChatResponse(BaseModel):
    session_id: UUID
    reply: str
