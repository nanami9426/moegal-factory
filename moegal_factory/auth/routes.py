import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from ..environment import ExecutionEnvironment, set_environment
from ..models.capabilities import Effort
from ..models.selection import available_models, chat_catalog, resolve_choice
from .avatar import MAX_AVATAR_BYTES, normalize_avatar
from .store import SESSION_SECONDS, Account, AuthStore, DuplicateUsername, TooManyAttempts, User

COOKIE = "moegal_login"
LOCAL_COOKIE = "moegal_local_login"
CLOUD_COOKIE = "moegal_cloud_login"
router = APIRouter(prefix="/auth", tags=["账号"])


class Credentials(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    password: str = Field(min_length=1, max_length=256, repr=False)


class Registration(Credentials):
    password: str = Field(min_length=8, max_length=256, repr=False)


class ModelVisibility(BaseModel):
    hidden_model_ids: list[Annotated[str, StringConstraints(
        strip_whitespace=True, min_length=1, max_length=1024, pattern=r"^[^\x00]+$",
    )]] = Field(max_length=4096)


class ModelEffort(BaseModel):
    model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1024, pattern=r"^[^\x00]+$")]
    reasoning_effort: Effort | None


class EnvironmentChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    environment: ExecutionEnvironment


class EnvironmentStatus(EnvironmentChoice):
    windows_available: bool
    sandbox_available: bool


def cookie_name(request: Request) -> str:
    runtime = request.app.state.runtime
    if runtime is None:
        return COOKIE
    return LOCAL_COOKIE if runtime.mode == "local" else CLOUD_COOKIE


def current_token(request: Request) -> str:
    return request.cookies.get(cookie_name(request), "")


async def require_user(request: Request) -> User:
    token = current_token(request)
    user = await request.app.state.auth.resolve(token) if token else None
    # EventSource 和浏览器直接下载无法自定义请求头，使用相同的账号一致性检查。
    if (user is None or request.headers.get("X-Moegal-User", user.id) != user.id
            or request.query_params.get("as_user", user.id) != user.id):
        raise HTTPException(401, "请重新登录。")
    return user


CurrentUser = Annotated[User, Depends(require_user)]


async def set_login(request: Request, response: Response, token: str) -> None:
    old = current_token(request)
    if old:
        await request.app.state.auth.revoke(old)
    response.set_cookie(cookie_name(request), token, max_age=SESSION_SECONDS, httponly=True, samesite="lax",
                        secure=request.url.scheme == "https" or request.app.state.server.secure_cookie)


@router.get("/runtime", summary="查询本入口提供的服务")
async def runtime_info(request: Request, response: Response) -> dict[str, str | bool]:
    runtime = request.app.state.runtime
    bridge = getattr(request.app.state, "desktop_bridge", None)
    nonce = request.headers.get("x-moegal-challenge", "")
    if bridge and len(nonce) == 32 and nonce.isascii() and nonce.isalnum():
        response.headers["X-Moegal-Bridge"] = bridge.id
        response.headers["X-Moegal-Proof"] = bridge.proof(nonce)
    return {"mode": runtime.mode if runtime else "legacy", "cloud_configured": bool(runtime and runtime.cloud_url)}


@router.post("/local-session", summary="在本机入口创建或恢复本机身份")
async def local_session(request: Request, response: Response) -> Account:
    if cookie_name(request) != LOCAL_COOKIE:
        raise HTTPException(404, "该服务不提供本机身份。")
    # 只允许本机界面主动发起。普通表单、跨站脚本和无来源的请求不能自动登录。
    if (request.headers.get("X-Moegal-Local") != "1"
            or request.headers.get("origin") != str(request.base_url).rstrip("/")):
        raise HTTPException(403, "请从本机工作台打开。")
    store: AuthStore = request.app.state.auth
    user = await store.resolve(current_token(request))
    if user is None:
        user, token = await store.local_session()
        await set_login(request, response, token)
    return await store.account(user)


@router.post("/register", status_code=201)
async def register(body: Registration, request: Request, response: Response) -> Account:
    if cookie_name(request) == LOCAL_COOKIE:
        raise HTTPException(403, "本机身份无需注册。")
    try:
        user, token = await request.app.state.auth.register(body.username, body.password)
    except DuplicateUsername:
        raise HTTPException(409, "用户名已被使用。") from None
    await set_login(request, response, token)
    return Account(**user.model_dump(), hidden_model_ids=[])


@router.post("/login")
async def login(body: Credentials, request: Request, response: Response) -> Account:
    if cookie_name(request) == LOCAL_COOKIE:
        raise HTTPException(403, "请使用本机身份。")
    store: AuthStore = request.app.state.auth
    try:
        result = await store.login(body.username, body.password, request.client.host if request.client else "local")
    except TooManyAttempts:
        raise HTTPException(429, "登录尝试过多，请五分钟后再试。", headers={"Retry-After": "300"}) from None
    if result is None:
        raise HTTPException(401, "用户名或密码错误。")
    user, token = result
    await set_login(request, response, token)
    return await store.account(user)


@router.get("/me")
async def me(request: Request, user: CurrentUser) -> Account:
    return await request.app.state.auth.account(user)


def _environment_status(
    request: Request,
    environment: ExecutionEnvironment,
) -> EnvironmentStatus:
    sessions = request.app.state.sessions
    return EnvironmentStatus(
        environment=environment,
        windows_available=sessions.windows_available(),
        sandbox_available=sessions.sandbox is not None,
    )


@router.get("/execution-environment", summary="查询工作区位置和命令可用性")
async def get_execution_environment(request: Request, user: CurrentUser) -> EnvironmentStatus:
    environment = await request.app.state.workspaces.environment(user.id)
    return _environment_status(request, environment)


@router.put("/execution-environment", summary="核对实例位置或保存旧部署的环境偏好")
async def put_execution_environment(
    body: EnvironmentChoice,
    request: Request,
    user: CurrentUser,
) -> EnvironmentStatus:
    """独立实例只允许确认其固定位置，旧版单库仍可保存账号偏好。

    Args:
        body: 用户选择的环境，不接受账号、执行路径或权限设置。
        request: 提供当前服务的执行能力和账号存储。
        user: 当前登录账号。
    """
    workspaces = request.app.state.workspaces
    workspaces.check_environment(body.environment)
    if not workspaces.fixed_environment:
        await set_environment(request.app.state.auth.pool, user.id, body.environment)
    return _environment_status(request, body.environment)


@router.put("/model-visibility", summary="设置聊天模型选择框中的隐藏项")
async def put_model_visibility(body: ModelVisibility, request: Request, user: CurrentUser) -> Account:
    """更新显示偏好，供应商离线时仍可保留之前隐藏的模型。

    Args:
        body: 完整隐藏名单，恢复默认时传空数组。
        request: 提供账号存储与模型目录的请求。
        user: 通过登录校验的账号。
    """
    hidden = set(body.hidden_model_ids)
    if hidden:
        catalog = await available_models(chat_catalog(request), refresh=False)
        if not any(model.id not in hidden for model in catalog.models):
            raise HTTPException(422, "请至少保留一个可用模型。")
    return await request.app.state.auth.set_hidden_models(user, sorted(hidden))


@router.put("/model-effort", summary="保存单个模型的思考强度")
async def put_model_effort(body: ModelEffort, request: Request, user: CurrentUser) -> ModelEffort:
    if body.reasoning_effort is not None:
        await resolve_choice(chat_catalog(request), body.model, body.reasoning_effort)
    await request.app.state.auth.set_model_effort(user, body.model, body.reasoning_effort)
    return body


@router.get("/avatar", response_class=Response, responses={200: {"content": {"image/png": {}}}})
async def get_avatar(request: Request, user: CurrentUser, v: str | None = None) -> Response:
    store: AuthStore = request.app.state.auth
    png = await store.get_avatar(user.id, v)
    if png is None:
        raise HTTPException(404, "未找到该头像。")
    return Response(png, media_type="image/png", headers={"X-Content-Type-Options": "nosniff"})


@router.put("/avatar", openapi_extra={
    "requestBody": {"required": True, "content": {"image/png": {"schema": {"type": "string", "format": "binary"}}}},
})
async def put_avatar(request: Request, user: CurrentUser) -> Account:
    """接收浏览器裁剪出的 256 × 256 PNG，校验成功后替换账号头像。

    Args:
        request: 以图片字节为正文的请求，最多 512 KiB。
        user: 当前登录账号。
    """
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "image/png":
        raise HTTPException(415, "请上传 PNG 格式的头像。")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_AVATAR_BYTES:
            raise HTTPException(413, "裁剪后的头像不能超过 512 KiB。")
        body.extend(chunk)
    try:
        png = await asyncio.to_thread(normalize_avatar, bytes(body))
    except ValueError:
        raise HTTPException(422, "请上传有效的 256 × 256 静态 PNG 图片。") from None
    store: AuthStore = request.app.state.auth
    return await store.account(await store.set_avatar(user, png))


@router.delete("/avatar")
async def reset_avatar(request: Request, user: CurrentUser) -> Account:
    store: AuthStore = request.app.state.auth
    return await store.account(await store.set_avatar(user, None))


@router.post("/logout", status_code=204)
async def logout(request: Request, user: CurrentUser) -> Response:
    await request.app.state.auth.revoke(current_token(request))
    response = Response(status_code=204)
    response.delete_cookie(cookie_name(request), httponly=True, samesite="lax", secure=request.url.scheme == "https"
                           or request.app.state.server.secure_cookie)
    return response
