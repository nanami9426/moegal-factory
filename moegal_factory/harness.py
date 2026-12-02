"""Request-scoped configuration for the two chat transports."""
from dataclasses import dataclass

from pydantic_ai import Agent, Conversation
from pydantic_ai.models.openai import OpenAIChatModel


@dataclass(frozen=True)
class ChatRun:
    agent: Agent[None, str]
    owner: str
    session_id: str
    model: OpenAIChatModel | None

    async def reply(self, prompt: str, conversation: Conversation):
        return await self.agent.run(prompt, conversation=conversation, model=self.model)

    def stream(self, prompt: str, conversation: Conversation, turn_id: str):
        return self.agent.run_stream_events(prompt, conversation=conversation, model=self.model, run_id=turn_id)
