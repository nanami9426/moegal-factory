import asyncio
from time import monotonic

from openai import AsyncOpenAI, OpenAIError
from pydantic import BaseModel, Field
from pydantic_ai.exceptions import ModelNotFoundError
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIResponsesModel
from pydantic_ai.profiles.openai import OpenAIModelProfile
from pydantic_ai.providers import Provider

from ..config import Model
from .capabilities import Effort, EffortOptions, effort_options, image_input_supported

UpstreamModel = OpenAIChatModel | OpenAIResponsesModel


class ModelOption(BaseModel):
    id: str
    name: str
    context_window: int | None = Field(default=None, gt=0, exclude_if=lambda value: value is None)
    supports_images: bool = True
    provider_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    provider_name: str | None = Field(default=None, exclude_if=lambda value: value is None)
    effort: EffortOptions | None = Field(default=None, exclude_if=lambda value: value is None)
    reasoning_effort: Effort | None = Field(default=None, exclude_if=lambda value: value is None)


class ModelList(BaseModel):
    default_model: str | None
    models: list[ModelOption]
    unavailable_providers: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)


class _UpstreamCatalog:
    """单个供应商的目录缓存和模型元数据。

    Args:
        provider: 共享 HTTP 客户端的上游适配器。
        key: 供应商稳定 ID。
        label: 网页中用于区分供应商的名称。
    """

    def __init__(self, provider: Provider[AsyncOpenAI], key: str, label: str) -> None:
        self.provider = provider
        self.key = key
        self.label = label
        self.snapshot: list[ModelOption] | None = None
        self._updated_at = 0.0
        self._lock = asyncio.Lock()

    def option(
        self, model_id: str, *, name: str | None = None,
        context_window: int | None = None, supports_images: bool | None = None, effort: object = None,
    ) -> ModelOption:
        if supports_images is None:
            supports_images = image_input_supported(model_id, self.provider)
        return ModelOption(id=f"{self.key}::{model_id}", name=f"{self.label} · {name or model_id}",
                           provider_id=self.key, provider_name=self.label, context_window=context_window,
                           supports_images=supports_images, effort=effort_options(self.key, model_id, effort))

    async def load(self, *, refresh: bool) -> list[ModelOption]:
        async with self._lock:
            # Opening the picker requests a fresh list. Chat turns can reuse it briefly.
            if not refresh and self.snapshot is not None and monotonic() - self._updated_at < 60:
                return self.snapshot

            client = self.provider.client.with_options(timeout=10, max_retries=0)
            page = await client.models.list()
            options = []
            for item in page.data:
                name = getattr(item, "name", None)
                window = getattr(item, "context_window", None)
                modalities = getattr(item, "input_modalities", None)
                image_support = getattr(item, "supports_images", None)
                supports_images = (image_support if isinstance(image_support, bool) else
                                   "image" in modalities if isinstance(modalities, list) else None)
                options.append(self.option(item.id, name=name if isinstance(name, str) and name.strip() else None,
                                            supports_images=supports_images, effort=getattr(item, "effort", None),
                                            context_window=window if type(window) is int and window > 0 else None))
            self.snapshot = options
            self._updated_at = monotonic()
            return options


class ModelCatalog:
    """多个供应商的统一目录与模型路由。

    Args:
        settings: 全局默认模型和各供应商配置。
        providers: 按配置名称索引的已启用供应商适配器。
    """

    def __init__(
        self, settings: Model, providers: dict[str, Provider[AsyncOpenAI]],
    ) -> None:
        self.default_model_id = settings.default_model
        self._sources = {name.casefold(): _UpstreamCatalog(provider, name.casefold(), name)
                         for name, provider in providers.items()}

    def _route(self, model_id: str) -> tuple[_UpstreamCatalog | None, str]:
        key, separator, upstream_id = model_id.partition("::")
        return (self._sources.get(key), upstream_id) if separator else (None, model_id)

    def _require_source(self, model_id: str) -> tuple[_UpstreamCatalog, str]:
        source, upstream_id = self._route(model_id)
        if source is None:
            raise ModelNotFoundError(model_id, "模型供应商未启用或已移除。")
        return source, upstream_id

    @property
    def configured_default(self) -> ModelOption:
        source, upstream_id = self._require_source(self.default_model_id)
        return source.option(upstream_id)

    @property
    def default_option(self) -> ModelOption:
        # 缺省聊天允许直接使用配置的默认模型，不要求上游目录在线。
        source, _ = self._require_source(self.default_model_id)
        for option in source.snapshot or []:
            if option.id == self.default_model_id:
                return option
        return self.configured_default

    async def find(self, model_id: str) -> ModelOption | None:
        """仅查询选中的供应商，其他供应商离线不影响聊天。

        Args:
            model_id: 网页或 API 提交的完整模型 ID。
        """
        source, _ = self._route(model_id)
        if source is None:
            return None
        options = await source.load(refresh=False)
        return next((option for option in options if option.id == model_id), None)

    def create_model(self, option: ModelOption) -> UpstreamModel:
        """从持久化模型 ID 选定供应商，将原始模型 ID 发送给该上游。

        Args:
            option: 当前轮次的模型及能力快照。
        """
        source, upstream_id = self._require_source(option.id)
        profile = OpenAIModelProfile(supports_image_input=option.supports_images)
        if option.context_window is not None:
            profile["context_window"] = option.context_window
        if source.key == "openai":
            # SDK 2.77 尚未识别 Astra 6.3。无状态工具续答需要连同结果回传加密推理项。
            if upstream_id == "gpt-6.3-astra" or upstream_id.startswith("gpt-6.3-astra-"):
                profile["openai_supports_encrypted_reasoning_content"] = True
            return OpenAIResponsesModel(
                upstream_id, provider=source.provider, profile=profile, settings={"openai_store": False},
            )
        return OpenAIChatModel(upstream_id, provider=source.provider, profile=profile)

    def model_override(self, option: ModelOption) -> UpstreamModel | None:
        """复用默认 Agent 模型，其他模型或能力不同的快照单独创建适配器。

        Args:
            option: 本轮或待恢复操作保存的模型快照。
        """
        default = self.configured_default
        if (option.id, option.supports_images, option.context_window) == (
            default.id, default.supports_images, default.context_window,
        ):
            return None
        return self.create_model(option)

    async def load(self, *, refresh: bool) -> ModelList:
        """并行刷新各目录，一个上游失败时保留其它上游的可用模型。

        Args:
            refresh: 是否忽略各自的短期缓存、重新查询目录。
        """
        async def fetch(source: _UpstreamCatalog) -> list[ModelOption] | OpenAIError:
            try:
                return await source.load(refresh=refresh)
            except OpenAIError as exc:
                return exc

        results = await asyncio.gather(*(fetch(source) for source in self._sources.values()))
        options, unavailable, errors = [], [], []
        for source, result in zip(self._sources.values(), results):
            if isinstance(result, OpenAIError):
                unavailable.append(source.label)
                errors.append(result)
            else:
                options.extend(result)
        if errors and len(errors) == len(results):
            raise errors[0]
        default = next((option.id for option in options if option.id == self.default_model_id), None)
        if default is None and options:
            default = options[0].id
        return ModelList(default_model=default, models=options, unavailable_providers=unavailable)
