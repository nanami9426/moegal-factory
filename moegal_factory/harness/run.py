"""Request-scoped configuration for the two chat transports."""

from dataclasses import dataclass

from pydantic_ai import Agent, Conversation
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.toolsets import FunctionToolset

from ..workspaces.client import WorkspaceFiles
from ..workspaces.tools import file_tools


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
