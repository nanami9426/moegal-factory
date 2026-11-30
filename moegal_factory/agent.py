import os

from pydantic_ai import Agent
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.deepseek import DeepSeekProvider

DEFAULT_MODEL = "deepseek-flash"


def create_provider() -> DeepSeekProvider:
    if not os.environ.get("DEEPSEEK_API_KEY", "").strip():
        raise RuntimeError("缺少环境变量 DEEPSEEK_API_KEY")
    return DeepSeekProvider()


def create_agent(provider: DeepSeekProvider | None = None) -> Agent[None, str]:
    return Agent(
        OpenAIChatModel(DEFAULT_MODEL, provider=provider or create_provider()),
        instructions="你是 Moegal Factory 的助手。结合当前对话的上下文回答问题，默认使用中文。",
    )
