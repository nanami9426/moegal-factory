from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field, StringConstraints

from ..harness.shell import Execution
from ..models.catalog import ModelOption


class SessionSummary(BaseModel):
    session_id: UUID
    workspace_id: UUID | None = None
    title: str
    updated_at: datetime
    title_pending: bool


class SessionList(BaseModel):
    sessions: list[SessionSummary]


class Turn(BaseModel):
    id: str
    user: str
    assistant: str
    thinking: str = ""
    executions: list[Execution] = Field(default_factory=list)
    model: ModelOption
    status: Literal["streaming", "completed", "failed"] = "completed"
    attempt: int = 1
    created_at: datetime
    thinking_started_at: datetime | None = None
    error: Literal["generation_failed", "model_unavailable", "interrupted"] | None = None


class SessionDetail(SessionSummary):
    turns: list[Turn]


class MessageInput(BaseModel):
    workspace_id: UUID | None = None
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] | None = None


class TurnInput(MessageInput):
    create_session: bool = False
    attempt: int = Field(default=1, ge=1)


class ChatRequest(MessageInput):
    session_id: UUID | None = None


class ChatResponse(BaseModel):
    session_id: UUID
    reply: str
