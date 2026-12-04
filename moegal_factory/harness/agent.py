from pydantic_ai import Agent
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.deepseek import DeepSeekProvider

from ..models.catalog import DEFAULT_MODEL


class MissingProviderKey(RuntimeError):
    pass


def create_provider(api_key: str) -> DeepSeekProvider:
    if not api_key.strip():
        raise MissingProviderKey("请在 harness.toml 中配置 model.api_key")
    return DeepSeekProvider(api_key=api_key)


def create_agent(provider: DeepSeekProvider) -> Agent[None, str]:
    return Agent(
        OpenAIChatModel(DEFAULT_MODEL, provider=provider),
        instructions="你是鸽酱，Moegal Factory 的助手。Moegal Factory 是一个制作 3D 模型、动作等游戏资产的工具集。结合当前对话的上下文回答问题，默认使用中文。",
    )


def create_title_agent(provider: DeepSeekProvider) -> Agent[None, str]:
    return Agent(
        OpenAIChatModel(DEFAULT_MODEL, provider=provider),
        instructions="根据首轮问答概括这段会话的主题。只输出一个简短具体的中文标题，最多二十个字。",
    )
