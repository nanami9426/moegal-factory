from hashlib import sha256

import httpx
import httpx2
from openai import AsyncOpenAI
from pydantic_ai import Agent
from pydantic_ai.providers import Provider
from pydantic_ai.providers.deepseek import DeepSeekProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider

from ..config import Upstream
from ..models.catalog import ModelCatalog


class MissingProviderKey(RuntimeError):
    pass


def create_provider(
    name: str, settings: Upstream, http_client: httpx.AsyncClient | httpx2.AsyncClient | None = None,
) -> Provider[AsyncOpenAI]:
    """创建配置指定的单个上游适配器，共享轨迹采集与重试策略。

    Args:
        name: 配置表中的供应商名称，用于选择协议适配器。
        settings: 上游地址和密钥。
        http_client: Harness 管理的 HTTP 客户端（可带轨迹钩子）。
    """
    api_key = settings.api_key.get_secret_value()
    if not api_key.strip():
        raise MissingProviderKey("请配置该供应商的 api_key")
    if name.casefold() == "deepseek":
        provider = DeepSeekProvider(base_url=settings.base_url, api_key=api_key, http_client=http_client)
    elif name.casefold() == "openai":
        provider = OpenAIProvider(base_url=settings.base_url, api_key=api_key, http_client=http_client)
    else:
        # 通用服务使用稳定但彼此隔离的标识，历史里的供应商专用数据不应发给另一个地址。
        service = f"{name.casefold()}:{settings.base_url}"
        identity = sha256(service.encode()).hexdigest()[:16]
        provider = OpenAICompatibleProvider(
            f"openai-compatible-{identity}", base_url=settings.base_url, api_key=api_key, http_client=http_client,
        )
    # 由 Harness 按模型步骤统一重试，避免 SDK 的重试与外层重试相乘。
    provider.client.max_retries = 0
    if http_client is not None:
        from .trajectory import upstream_request
        provider.moegal_wire_trace = upstream_request in http_client.event_hooks["request"]
    return provider


def create_agent(catalog: ModelCatalog) -> Agent[None, str]:
    return Agent(catalog.create_model(catalog.configured_default))


def create_title_agent(catalog: ModelCatalog) -> Agent[None, str]:
    return Agent(
        catalog.create_model(catalog.configured_default),
        instructions="根据首轮问答概括这段会话的主题。只输出一个简短具体的中文标题，最多二十个字。",
    )
