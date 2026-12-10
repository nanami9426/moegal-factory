from openai import AsyncOpenAI
from pydantic_ai.providers import Provider


def image_input_supported(model_id: str, provider: Provider[AsyncOpenAI]) -> bool:
    """目录缺失视觉能力时，采用 SDK 的明确声明，否则默认支持。

    Args:
        model_id: 上游原始模型 ID。
        provider: 上游 SDK 适配器。
    """
    profile = provider.model_profile(model_id) or {}
    explicit = profile.get("supports_image_input")
    if isinstance(explicit, bool):
        return explicit
    return True
