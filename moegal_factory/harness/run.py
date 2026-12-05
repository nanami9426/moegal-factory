"""Request-scoped configuration for the two chat transports."""

from contextlib import asynccontextmanager
from dataclasses import dataclass

from pydantic_ai import Agent, Conversation
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.toolsets import FunctionToolset

from .shell import ShellTurn
from ..workspaces.client import WorkspaceFiles
from ..workspaces.tools import file_tools


@dataclass(frozen=True)
class ChatRun:
    agent: Agent[None, str]
    owner: str
    session_id: str
    model: OpenAIChatModel | None
    files: WorkspaceFiles | None = None

    shell: ShellTurn | None = None

    def toolsets(self) -> list[FunctionToolset]:
        tools = [file_tools(self.files)] if self.files else []
        if self.shell:
            tools.append(self.shell.tools())
        return tools

    async def reply(self, prompt: str, conversation: Conversation):
        try:
            return await self.agent.run(prompt, conversation=conversation, model=self.model, toolsets=self.toolsets())

        finally:
            if self.shell:
                await self.shell.close()

    @asynccontextmanager
    async def stream(self, prompt: str, conversation: Conversation, turn_id: str):
        try:
            async with self.agent.run_stream_events(prompt, conversation=conversation, model=self.model, run_id=turn_id,
                                                   toolsets=self.toolsets()) as events:
                yield events
        finally:
            if self.shell:
                await self.shell.close()
