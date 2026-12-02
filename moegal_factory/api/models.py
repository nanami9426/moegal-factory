from fastapi import APIRouter, Request

from ..auth.routes import CurrentUser
from ..models import ModelList
from .model_selection import available_models, chat_catalog

router = APIRouter()


@router.get("/models", summary="查询可用的 DeepSeek 模型")
async def list_models(request: Request, user: CurrentUser) -> ModelList:
    return await available_models(chat_catalog(request), refresh=True)
