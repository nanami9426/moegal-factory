import asyncio
from time import monotonic

from pydantic import BaseModel, Field
from pydantic_ai.providers.deepseek import DeepSeekProvider

DEFAULT_MODEL = "deepseek-flash"


class ModelOption(BaseModel):
    id: str
    name: str
    context_window: int | None = Field(default=None, gt=0, exclude_if=lambda value: value is None)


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
                options.append(ModelOption(id=item.id, name=getattr(item, "name", None) or item.id,
                                           context_window=window if type(window) is int and window > 0 else None))
            default = next((item.id for item in options if item.id == DEFAULT_MODEL), None)
            if default is None and options:
                default = options[0].id
            self._snapshot = ModelList(default_model=default, models=options)
            self._updated_at = monotonic()
            return self._snapshot
