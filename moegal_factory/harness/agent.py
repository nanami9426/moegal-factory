from pydantic_ai import Agent
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.deepseek import DeepSeekProvider

from ..models.catalog import DEFAULT_MODEL


class MissingProviderKey(RuntimeError):
    pass


def create_provider(api_key: str, http_client=None) -> DeepSeekProvider:
    if not api_key.strip():
        raise MissingProviderKey("请在 harness.toml 中配置 model.api_key")
    provider = DeepSeekProvider(api_key=api_key, http_client=http_client)
    # 由 Harness 按模型步骤统一重试，避免 SDK 的重试与外层重试相乘。
    provider.client.max_retries = 0
    if http_client is not None:
        from .trajectory import upstream_request
        provider.moegal_wire_trace = upstream_request in http_client.event_hooks["request"]
    return provider


def create_agent(provider: DeepSeekProvider) -> Agent[None, str]:
    return Agent(OpenAIChatModel(DEFAULT_MODEL, provider=provider))


def create_title_agent(provider: DeepSeekProvider) -> Agent[None, str]:
    return Agent(
        OpenAIChatModel(DEFAULT_MODEL, provider=provider),
        instructions="根据首轮问答概括这段会话的主题。只输出一个简短具体的中文标题，最多二十个字。",
    )
