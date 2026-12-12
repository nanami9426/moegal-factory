import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, StringConstraints

from .avatar import MAX_AVATAR_BYTES, normalize_avatar
from .store import SESSION_SECONDS, AuthStore, DuplicateUsername, TooManyAttempts, User

COOKIE = "moegal_login"
router = APIRouter(prefix="/auth", tags=["账号"])


class Credentials(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    password: str = Field(min_length=1, max_length=256, repr=False)


class Registration(Credentials):
    password: str = Field(min_length=8, max_length=256, repr=False)


def current_token(request: Request) -> str:
    return request.cookies.get(COOKIE, "")


async def require_user(request: Request) -> User:
    token = current_token(request)
    user = await request.app.state.auth.resolve(token) if token else None
    if user is None or request.headers.get("X-Moegal-User", user.id) != user.id:
        raise HTTPException(401, "请重新登录。")
    return user


CurrentUser = Annotated[User, Depends(require_user)]


async def set_login(request: Request, response: Response, token: str) -> None:
    old = current_token(request)
    if old:
        await request.app.state.auth.revoke(old)
    response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, httponly=True, samesite="lax",
                        secure=request.url.scheme == "https" or request.app.state.server.secure_cookie)


@router.post("/register", status_code=201)
async def register(body: Registration, request: Request, response: Response) -> User:
    try:
        user, token = await request.app.state.auth.register(body.username, body.password)
    except DuplicateUsername:
        raise HTTPException(409, "用户名已被使用。") from None
    await set_login(request, response, token)
    return user


@router.post("/login")
async def login(body: Credentials, request: Request, response: Response) -> User:
    store: AuthStore = request.app.state.auth
    try:
        result = await store.login(body.username, body.password, request.client.host if request.client else "local")
    except TooManyAttempts:
        raise HTTPException(429, "登录尝试过多，请五分钟后再试。", headers={"Retry-After": "300"}) from None
    if result is None:
        raise HTTPException(401, "用户名或密码错误。")
    user, token = result
    await set_login(request, response, token)
    return user


@router.get("/me")
def me(user: CurrentUser) -> User:
    return user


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
async def put_avatar(request: Request, user: CurrentUser) -> User:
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
    return await store.set_avatar(user, png)


@router.delete("/avatar")
async def reset_avatar(request: Request, user: CurrentUser) -> User:
    store: AuthStore = request.app.state.auth
    return await store.set_avatar(user, None)


@router.post("/logout", status_code=204)
async def logout(request: Request, user: CurrentUser) -> Response:
    await request.app.state.auth.revoke(current_token(request))
    response = Response(status_code=204)
    response.delete_cookie(COOKIE, httponly=True, samesite="lax", secure=request.url.scheme == "https"
                           or request.app.state.server.secure_cookie)
    return response
