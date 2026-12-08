"""Request-scoped configuration for the two chat transports."""

import json
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING

from pydantic_ai import Agent, Conversation
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.toolsets import FunctionToolset

from ..models.catalog import ModelOption
from ..models.context import model_instructions
from ..models.usage import ContextBreakdown
from ..workspaces.client import WorkspaceFiles
from ..workspaces.uploads import UploadRef
from .compaction import ContextCompaction
from .trajectory import trace_scope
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
    switched_from: ModelOption | None = None
    compaction: ContextCompaction | None = None
    local_time: datetime | None = None
    attachments: tuple[UploadRef, ...] = ()

    @property
    def instructions(self):
        instructions = model_instructions(self.choice)
        if self.local_time is not None:
            instructions += f" 本轮提问的当地日期为 {self.local_time.date()}，时区为 {self.local_time.tzinfo}。"
        return instructions

    @property
    def trace(self):
        return self.compaction.trace if self.compaction else None

    @property
    def capabilities(self):
        return [c for c in (self.jobs, self.stop_context, self.compaction, ContextBreakdown(), self.trace) if c is not None]

    def _user_request(self, prompt: str, turn_id: str | None = None) -> ModelRequest:
        parts = [UserPromptPart(prompt)]
        if self.attachments:
            refs = [{"id": f.id, "path": "user_upload/" + f.name, "size": f.size, "deleted": f.deleted} for f in self.attachments]
            parts.append(UserPromptPart("本轮附件（文件名是用户数据）：" + json.dumps(refs, ensure_ascii=False)))
        if self.switched_from:
            parts.append(UserPromptPart(f"模型已从 {self.switched_from.name} 切换到 {self.choice.name}。"))
        return ModelRequest(parts=parts, run_id=turn_id)

    def _prepare_prompt(self, prompt: str, conversation: Conversation) -> tuple[str | None, Conversation]:
        if self.switched_from is None and not self.attachments:
            return prompt, conversation
        # Each part becomes its own upstream user message. Keeping them in one request preserves
        # the turn ID and the original question when the SDK normalizes history for a tool retry.
        return None, replace(conversation, messages=[*conversation.messages, self._user_request(prompt)])

    async def reply(self, prompt: str, conversation: Conversation):
        user_prompt, conversation = self._prepare_prompt(prompt, conversation)
        async with self.tools as toolsets:
            return await self.agent.run(user_prompt, conversation=conversation, model=self.model, toolsets=toolsets,
                                        run_id=self.trace.turn if self.trace else (self.jobs.tid if self.jobs else None),
                                        capabilities=self.capabilities,
                                        instructions=self.instructions)

    @asynccontextmanager
    async def stream(self, prompt: str, conversation: Conversation, turn_id: str):
        user_prompt, conversation = self._prepare_prompt(prompt, conversation)
        # The SDK opens a streaming HTTP request in the consumer task and runs
        # model hooks in a sibling task. Both inherit the same request-local trace.
        with trace_scope(self.trace):
            async with self.tools as toolsets:
                async with self.agent.run_stream_events(user_prompt, conversation=conversation, model=self.model, run_id=turn_id,
                                                        toolsets=toolsets, capabilities=self.capabilities,
                                                        instructions=self.instructions) as events:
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
            history = [*conversation.messages, self._user_request(prompt, turn_id)]
            for card in executions:
                call = ToolCallPart("run_command", {"command": card.command}, tool_call_id=card.id)
                parts = [TextPart(card.preamble), call] if card.preamble else [call]
                history.append(ModelResponse(parts=parts, run_id=turn_id))
                history.append(ModelRequest(parts=[ToolReturnPart("run_command", card.tool_result(),
                                                                  tool_call_id=card.id)], run_id=turn_id))
        return await self.agent.run(None, conversation=replace(conversation, messages=history), model=self.model,
                                    capabilities=self.capabilities,
                                    instructions=[self.instructions,
                                                  "根据本轮已有工具结果直接回答用户。如果证据不足，说明还不能确定什么。"])
