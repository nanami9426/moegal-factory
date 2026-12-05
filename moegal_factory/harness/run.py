"""Request-scoped configuration for the two chat transports."""

from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from pydantic_ai import Agent, Conversation
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.toolsets import FunctionToolset

from ..models.catalog import ModelOption
from ..models.context import model_instructions
from ..workspaces.client import WorkspaceFiles
from .shell import Execution

if TYPE_CHECKING:
    from ..chat.jobs import RunJobs


@dataclass(frozen=True)
class ChatRun:
    agent: Agent[None, str]
    owner: str
    session_id: str
    model: OpenAIChatModel | None
    choice: ModelOption
    files: WorkspaceFiles | None
    tools: AbstractAsyncContextManager[list[FunctionToolset]]
    jobs: "RunJobs | None" = None
    stop_context: AbstractCapability | None = None
    task_update: bool = False

    @property
    def capabilities(self):
        return [capability for capability in (self.jobs, self.stop_context) if capability is not None]

    def instructions(self, conversation: Conversation) -> str:
        return model_instructions(self.choice, conversation.messages, task_update=self.task_update)

    async def reply(self, prompt: str, conversation: Conversation):
        async with self.tools as toolsets:
            return await self.agent.run(prompt, conversation=conversation, model=self.model, toolsets=toolsets,
                                        run_id=self.jobs.tid if self.jobs else None, capabilities=self.capabilities,
                                        instructions=self.instructions(conversation))

    @asynccontextmanager
    async def stream(self, prompt: str, conversation: Conversation, turn_id: str):
        async with self.tools as toolsets:
            async with self.agent.run_stream_events(prompt, conversation=conversation, model=self.model, run_id=turn_id,
                                                    toolsets=toolsets, capabilities=self.capabilities,
                                                    instructions=self.instructions(conversation)) as events:
                yield events

    async def answer_from_commands(self, prompt: str, conversation: Conversation, turn_id: str,
                                   executions: list[Execution], captured: list[ModelMessage]):
        # Resume at the last actual tool return, discarding any incomplete model response after it.
        for index in range(len(captured) - 1, -1, -1):
            message = captured[index]
            if (message.run_id == turn_id and isinstance(message, ModelRequest)
                    and any(isinstance(part, ToolReturnPart) for part in message.parts)):
                history = captured[:index + 1]
                break
        else:
            # After a reload only the persisted command records are available.
            history = [*conversation.messages, ModelRequest(parts=[UserPromptPart(prompt)], run_id=turn_id)]
            for card in executions:
                call = ToolCallPart("run_command", {"command": card.command}, tool_call_id=card.id)
                parts = [TextPart(card.preamble), call] if card.preamble else [call]
                history.append(ModelResponse(parts=parts, run_id=turn_id))
                history.append(ModelRequest(parts=[ToolReturnPart("run_command", card.tool_result(),
                                                                  tool_call_id=card.id)], run_id=turn_id))
        return await self.agent.run(None, conversation=replace(conversation, messages=history), model=self.model,
                                    capabilities=self.capabilities,
                                    instructions=[self.instructions(conversation),
                                                  "根据本轮已有工具结果直接回答用户。如果证据不足，说明还不能确定什么。"])
