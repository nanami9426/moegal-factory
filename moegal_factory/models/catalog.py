import asyncio
from time import monotonic

from pydantic import BaseModel, Field, model_validator
from pydantic_ai.providers.deepseek import DeepSeekProvider

DEFAULT_MODEL = "deepseek-flash"


class ModelOption(BaseModel):
    id: str
    name: str
    context_window: int | None = Field(default=None, gt=0, exclude_if=lambda value: value is None)
    supports_images: bool = False

    @model_validator(mode="before")
    @classmethod
    def default_image_support(cls, data):
        if isinstance(data, dict) and "supports_images" not in data:
            data = {**data, "supports_images": data.get("id") in {DEFAULT_MODEL, "deepseek-v4-flash-vision-exp"}}
        return data


class ModelList(BaseModel):
    default_model: str | None
    models: list[ModelOption]


class ModelCatalog:
    def __init__(self, provider: DeepSeekProvider):
        self.provider = provider
        self._snapshot: ModelList | None = None
        self._updated_at = 0.0
        self._lock = asyncio.Lock()

    @property
    def default_option(self) -> ModelOption:
        if self._snapshot:
            for option in self._snapshot.models:
                if option.id == DEFAULT_MODEL:
                    return option
        return ModelOption(id=DEFAULT_MODEL, name=DEFAULT_MODEL)

    async def load(self, *, refresh: bool) -> ModelList:
        async with self._lock:
            # Opening the picker requests a fresh list. Chat turns can reuse it briefly.
            if not refresh and self._snapshot is not None and monotonic() - self._updated_at < 60:
                return self._snapshot

            client = self.provider.client.with_options(timeout=10, max_retries=0)
            page = await client.models.list()
            options = []
            for item in page.data:
                window = getattr(item, "context_window", None)
                modalities = getattr(item, "input_modalities", None)
                image_support = getattr(item, "supports_images", None)
                supports_images = (image_support if isinstance(image_support, bool) else
                                   "image" in modalities if isinstance(modalities, list) else
                                   item.id in {DEFAULT_MODEL, "deepseek-v4-flash-vision-exp"})
                options.append(ModelOption(id=item.id, name=getattr(item, "name", None) or item.id,
                                           supports_images=supports_images,
                                           context_window=window if type(window) is int and window > 0 else None))
            default = next((item.id for item in options if item.id == DEFAULT_MODEL), None)
            if default is None and options:
                default = options[0].id
            self._snapshot = ModelList(default_model=default, models=options)
            self._updated_at = monotonic()
            return self._snapshot
