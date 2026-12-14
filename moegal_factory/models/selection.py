from fastapi import HTTPException, Request
from openai import OpenAIError

from .capabilities import Effort
from .catalog import ModelCatalog, ModelList, ModelOption, UpstreamModel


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


async def resolve_choice(
    catalog: ModelCatalog,
    model_id: str | None,
    effort: Effort | None,
) -> ModelOption:
    """校验本次选择，保留未指定强度时默认模型无需联网发现的行为。

    Args:
        catalog: 当前应用的上游目录。
        model_id: 带供应商前缀的模型 ID，省略时使用配置的默认模型。
        effort: 本轮指定的档位，None 表示交给供应商决定。
    """
    if model_id is None and effort is None:
        return catalog.default_option
    try:
        option = await catalog.find(model_id or catalog.default_model_id)
    except OpenAIError:
        raise HTTPException(status_code=502, detail="暂时无法获取所选供应商的模型列表，请重试。") from None
    if option is None:
        raise unavailable_model()
    if effort is None:
        return option
    if not option.effort or not option.effort.accepts(effort):
        raise HTTPException(422, detail={"code": "effort_unavailable", "message": "该模型不支持所选思考强度，请重新选择。"})
    # 目录快照由所有账号共享，不能直接写入本轮选择。
    return option.model_copy(update={"reasoning_effort": effort})


async def select_model(
    catalog: ModelCatalog,
    model_id: str | None,
    effort: Effort | None = None,
) -> tuple[ModelOption, UpstreamModel | None]:
    option = await resolve_choice(catalog, model_id, effort)
    return option, catalog.model_override(option)
