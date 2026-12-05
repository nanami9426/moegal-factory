from collections.abc import Sequence

from pydantic_ai.messages import ModelMessage, ModelResponse

from .catalog import ModelOption


def last_user_model(messages: Sequence[ModelMessage]) -> ModelOption | None:
    """Read the last committed answer to a user, skipping tool calls and automatic task updates."""
    for message in reversed(messages):
        if isinstance(message, ModelResponse) and message.metadata and not message.metadata.get("moegal_task_update"):
            if snapshot := message.metadata.get("moegal_model"):
                return ModelOption.model_validate(snapshot)
    return None


def switched_from(previous: ModelOption | None, current: ModelOption) -> ModelOption | None:
    return previous if previous and previous.id != current.id else None


def model_instructions(current: ModelOption, messages: Sequence[ModelMessage], *, task_update: bool) -> str:
    identity = f"本轮上游模型是 {current.name}（模型 ID：{current.id}）。"
    if not task_update and (previous := switched_from(last_user_model(messages), current)):
        return f"{identity}\n模型已从 {previous.name} 切换到 {current.name}。"
    return identity
