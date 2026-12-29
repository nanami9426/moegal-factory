"""本机工作台的同源云端入口。只转发业务 API，不接触云端数据库或节点凭据。"""

import hashlib
import re

import httpx
from anyio import CancelScope
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from .auth.routes import CLOUD_COOKIE, current_token
from .auth.store import SESSION_SECONDS

router = APIRouter()
API_ROOTS = frozenset({"auth", "chat", "models", "sessions", "workspaces", "uploads", "tasks"})
_REQUEST_HEADERS = (
    "accept", "content-type", "content-length", "range", "if-range", "last-event-id",
    "idempotency-key", "x-moegal-user",
)
_RESPONSE_HEADERS = (
    "content-type", "content-length", "content-encoding", "content-range", "accept-ranges",
    "content-disposition", "etag", "last-modified", "x-accel-buffering", "retry-after",
)


def cloud_cookie_name(target: str) -> str:
    """区分各云端入口的登录态，桌面下载与同源代理使用完全相同的名称。"""
    return "moegal_remote_" + hashlib.sha256(target.encode()).hexdigest()[:16]


class CloudResponse(StreamingResponse):
    """传递 SSE、预览与大文件分块，客户端断开时关闭云端连接。

    Args:
        upstream: 已收到响应头的云端 HTTP 流。
    """

    def __init__(self, upstream: httpx.Response) -> None:
        self.upstream = upstream
        headers = {name: upstream.headers[name] for name in _RESPONSE_HEADERS if name in upstream.headers}
        # 即使云端反向代理意外返回 HTML 错误页，也不能在本机工作台的源下运行脚本。
        headers.update({
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'",
        })
        super().__init__(upstream.aiter_raw(), status_code=upstream.status_code, headers=headers)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with CancelScope(shield=True):
                await self.upstream.aclose()


@router.api_route(
    "/api/cloud/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"],
    include_in_schema=False,
)
async def proxy_cloud(request: Request, path: str) -> Response:
    """将本机用户的请求发送给固定的云端站点，两个登录会话始终分开。

    Args:
        request: 已通过本机同源检查的请求，上传原件直接以字节流发送。
        path: 云端业务路径。文件名在查询串中，路径本身只含操作名和 ID。
    """
    state = request.app.state
    runtime = state.runtime
    if (not runtime or not runtime.cloud_url or path.split("/", 1)[0] not in API_ROOTS
            or not re.fullmatch(r"[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*(?:\.json)?", path)):
        raise HTTPException(404, "没有配置该云端服务或接口不存在。")
    # X-Moegal-User 和 as_user 是云端身份，不能拿来校验本机账号。
    if not await state.auth.resolve(current_token(request)):
        raise HTTPException(401, "本机会话已过期。", headers={"X-Moegal-Login": "local"})
    target = runtime.cloud_url
    cookie = cloud_cookie_name(target)
    headers = {key: request.headers[key] for key in _REQUEST_HEADERS if key in request.headers}
    headers.update({"accept-encoding": "identity", "x-moegal-proxy": "cloud"})
    if token := request.cookies.get(cookie):
        if re.fullmatch(r"[A-Za-z0-9_-]+", token):
            headers["cookie"] = f"{CLOUD_COOKIE}={token}"

    # 使用无 Cookie 存储的底层传输，禁止共享客户端把一个浏览器的登录带到下一个浏览器。
    url = httpx.URL(f"{target}/api/cloud/{path}").copy_with(query=request.scope["query_string"] or None)
    body = request.stream() if request.method in {"POST", "PUT", "PATCH"} else None
    outgoing = httpx.Request(
        request.method, url, headers=headers, content=body,
        extensions={"timeout": httpx.Timeout(120, connect=4, pool=5).as_dict()},
    )
    logout = path == "auth/logout" and request.method == "POST"
    secure = request.url.scheme == "https" or state.server.secure_cookie
    try:
        upstream = await state.cloud_transport.handle_async_request(outgoing)
        upstream.request = outgoing
    except httpx.HTTPError:
        if not logout:
            raise HTTPException(503, "暂时无法连接云端服务。") from None
        # 离线时仍能在本机退出，远端令牌在服务端按原期限失效。
        response = Response(status_code=204)
        response.delete_cookie(cookie, path="/api/cloud", httponly=True, secure=secure, samesite="lax")
        return response
    if upstream.is_redirect:
        await upstream.aclose()
        raise HTTPException(502, "云端接口返回了意外的重定向。")
    result = CloudResponse(upstream)
    # 另一标签页可能已经换号，旧页面收到 401 时不可删除新账号的 Cookie。
    if logout and upstream.status_code == 204:
        result.delete_cookie(cookie, path="/api/cloud", httponly=True, secure=secure, samesite="lax")
    elif path in {"auth/login", "auth/register"} and upstream.is_success:
        issued = upstream.cookies.get(CLOUD_COOKIE)
        if not issued or not re.fullmatch(r"[A-Za-z0-9_-]+", issued):
            await upstream.aclose()
            raise HTTPException(502, "云端未签发有效的登录会话。")
        result.set_cookie(cookie, issued, path="/api/cloud", max_age=SESSION_SECONDS,
                          httponly=True, secure=secure, samesite="lax")
    return result
