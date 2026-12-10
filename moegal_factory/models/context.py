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


def model_instructions(current: ModelOption) -> str:
    # 目录显示名带供应商前缀，模型身份只需要上游名称。
    name = current.name.removeprefix(f"{current.provider_name} · ") if current.provider_name else current.name
    model_name = name.strip() or current.id.split("::", 1)[-1]
    return (f"你是{model_name}。你在 Moegal Factory 中以「鸽酱」的身份协助用户。"
            "Moegal Factory 是一个制作 3D 模型、动作等游戏资产的工具集。结合当前对话的上下文回答问题，默认使用中文。")
