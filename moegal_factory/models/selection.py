from fastapi import HTTPException, Request
from openai import OpenAIError
from pydantic_ai.models.openai import OpenAIChatModel

from .catalog import ModelCatalog, ModelList, ModelOption


async def available_models(catalog: ModelCatalog, *, refresh: bool) -> ModelList:
    try:
        return await catalog.load(refresh=refresh)
    except OpenAIError:
        raise HTTPException(status_code=502, detail="暂时无法获取上游模型列表，请重试。") from None


def chat_catalog(request: Request) -> ModelCatalog:
    if request.app.state.catalog is None:
        raise HTTPException(503, "聊天服务尚未配置上游模型 API Key。")
    return request.app.state.catalog


def unavailable_model() -> HTTPException:
    return HTTPException(
        status_code=422,
        detail={"code": "model_unavailable", "message": "所选模型已不可用，请重新选择。"},
    )


async def select_model(catalog: ModelCatalog, model_id: str | None) -> tuple[ModelOption, OpenAIChatModel | None]:
    if model_id is None:
        option = catalog.default_option
        return option, catalog.model_override(option)
    try:
        option = await catalog.find(model_id)
    except OpenAIError:
        raise HTTPException(status_code=502, detail="暂时无法获取所选供应商的模型列表，请重试。") from None
    if option is not None:
        return option, catalog.model_override(option)
    raise unavailable_model()
