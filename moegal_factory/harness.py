"""Request-scoped configuration for the two chat transports."""

import asyncio
from dataclasses import dataclass
from uuid import UUID

from pydantic_ai import Agent, Conversation
from pydantic_ai.conversation_store import ConversationRecord
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.toolsets import FunctionToolset

from .workspaces.files import WorkspaceError, WorkspaceFiles
from .workspaces.store import Workspaces
from .workspaces.tools import file_tools


def bound_workspace(record: ConversationRecord) -> UUID | None:
    value = (record.metadata or {}).get("workspace_id")
    return UUID(value) if value else None


async def select_workspace(store: Workspaces, owner: str, record: ConversationRecord | None,
                           requested: UUID | None, explicit: bool) -> WorkspaceFiles | None:
    bound = bound_workspace(record) if record else None
    selected = requested if explicit else bound
    files = await asyncio.to_thread(store.open, owner, selected) if selected else None
    if record and explicit and selected != bound:
        raise WorkspaceError(409, "已有会话的项目绑定不可更改。")
    return files


@dataclass(frozen=True)
class ChatRun:
    agent: Agent[None, str]
    owner: str
    session_id: str
    model: OpenAIChatModel | None
    files: WorkspaceFiles | None = None

    def toolsets(self) -> list[FunctionToolset]:
        return [file_tools(self.files)] if self.files else []

    async def reply(self, prompt: str, conversation: Conversation):
        return await self.agent.run(prompt, conversation=conversation, model=self.model, toolsets=self.toolsets())

    def stream(self, prompt: str, conversation: Conversation, turn_id: str):
        return self.agent.run_stream_events(prompt, conversation=conversation, model=self.model, run_id=turn_id,
                                            toolsets=self.toolsets())
