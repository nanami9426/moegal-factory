"""Request-scoped configuration for the two chat transports."""

from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass

from pydantic_ai import Agent, Conversation
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.toolsets import FunctionToolset

from ..workspaces.client import WorkspaceFiles


@dataclass(frozen=True)
class ChatRun:
    agent: Agent[None, str]
    owner: str
    session_id: str
    model: OpenAIChatModel | None
    files: WorkspaceFiles | None
    tools: AbstractAsyncContextManager[list[FunctionToolset]]

    async def reply(self, prompt: str, conversation: Conversation):
        async with self.tools as toolsets:
            return await self.agent.run(prompt, conversation=conversation, model=self.model, toolsets=toolsets)

    @asynccontextmanager
    async def stream(self, prompt: str, conversation: Conversation, turn_id: str):
        async with self.tools as toolsets:
            async with self.agent.run_stream_events(prompt, conversation=conversation, model=self.model, run_id=turn_id,
                                                    toolsets=toolsets) as events:
                yield events
