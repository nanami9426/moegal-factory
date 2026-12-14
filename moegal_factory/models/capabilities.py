import re
from typing import Literal, get_args

from openai import AsyncOpenAI
from pydantic import BaseModel
from pydantic_ai.providers import Provider


Effort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]


class EffortOptions(BaseModel, frozen=True):
    """可调节的推理档位。关闭思考单独表示，默认值未知时不做推断。"""

    supported_levels: tuple[Effort, ...]
    default_level: Effort | None = None
    can_disable: bool = False

    def accepts(self, effort: Effort) -> bool:
        return self.can_disable if effort == "none" else effort in self.supported_levels


# 按 OpenAI 各型号的官方说明分组。只匹配明确的型号和日期快照，避免误判同名前缀的变体。
_STANDARD: tuple[Effort, ...] = ("low", "medium", "high")
_EXTENDED: tuple[Effort, ...] = (*_STANDARD, "xhigh")
_MAXIMUM: tuple[Effort, ...] = (*_EXTENDED, "max")
_PRO: tuple[Effort, ...] = ("medium", "high", "xhigh")
_OPENAI_EFFORTS = {
    name: EffortOptions(supported_levels=levels, default_level=default, can_disable=disable)
    for names, levels, default, disable in (
        (("o1", "o3", "o3-mini", "o4-mini"), _STANDARD, "medium", False),
        (("gpt-5", "gpt-5-mini", "gpt-5-nano"), ("minimal", *_STANDARD), "medium", False),
        (("gpt-5-pro",), ("high",), "high", False),
        (("gpt-5.1",), _STANDARD, "none", True),
        (("gpt-5.2", "gpt-5.4", "gpt-5.4-mini", "gpt-5.4-nano"), _EXTENDED, "none", True),
        (("gpt-5.5",), _EXTENDED, "medium", True),
        (("gpt-5.2-pro",), _PRO, None, False),
        (("gpt-5.4-pro",), _PRO, "medium", False),
        (("gpt-5.5-pro",), _PRO, "high", False),
        (("gpt-5.2-codex", "gpt-5.3-codex"), _EXTENDED, None, False),
        (("gpt-5.6", "gpt-5.6-sol", "gpt-5.6-luna", "gpt-5.6-terra",
          "gpt-6-sol", "gpt-6-luna", "gpt-6.1-terra"), _MAXIMUM, "medium", True),
        (("gpt-6.1-sol",), _MAXIMUM, "medium", False),
        (("gpt-6-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.3-astra"), _MAXIMUM, None, False),
    )
    for name in names
}


def effort_options(provider_id: str, model_id: str, metadata: object) -> EffortOptions | None:
    """解析上游声明的档位，缺少声明时仅使用已知型号的能力表。

    Args:
        provider_id: 配置中规范化的供应商 ID。
        model_id: 上游返回的原始模型 ID。
        metadata: 模型列表中可选的 effort 对象。
    """
    if isinstance(metadata, dict) and isinstance(levels := metadata.get("supported_levels"), list):
        supported = tuple(dict.fromkeys(level for level in levels if level in get_args(Effort) and level != "none"))
        if not supported:
            return None
        disable = "none" in levels or metadata.get("can_disable") is True
        if provider_id == "deepseek" and model_id in {"deepseek-flash", "deepseek-v4-pro", "deepseek-v4-flash"}:
            disable = True
        default = metadata.get("default_level")
        return EffortOptions(
            supported_levels=supported, can_disable=disable,
            default_level=default if default in supported or (default == "none" and disable) else None,
        )
    if provider_id == "openai":
        return _OPENAI_EFFORTS.get(re.sub(r"-\d{4}-\d{2}-\d{2}$", "", model_id))
    return None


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
