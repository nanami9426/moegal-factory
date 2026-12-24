"""工作区下载和附件下载共用的流式 HTTP 转发。"""

from urllib.parse import quote

import httpx
from anyio import CancelScope
from fastapi import Request
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send


def download_headers(request: Request) -> dict[str, str]:
    """只向工作区转发字节范围和续传条件，账号凭据不出 Harness。"""
    headers = {"Accept-Encoding": "identity"}
    for field in ("range", "if-range"):
        if values := request.headers.getlist(field):
            headers[field] = ",".join(values)
    return headers


class _DownloadResponse(StreamingResponse):
    """转发文件流，浏览器提前关闭或网络中断时也释放上游连接和本机句柄。

    Args:
        source: 工作区已打开的文件响应。
        name: 已经校验过的文件名，用于生成下载提示。
    """

    def __init__(self, source: httpx.Response, name: str) -> None:
        self.source = source
        headers = {
            key: source.headers[key] for key in (
                "Content-Length", "Content-Range", "Accept-Ranges", "ETag", "Last-Modified",
            ) if key in source.headers
        }
        headers.update({
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(name, safe=""),
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        })
        super().__init__(
            source.aiter_bytes(), status_code=source.status_code,
            media_type="application/octet-stream", headers=headers,
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with CancelScope(shield=True):
                await self.source.aclose()


def relay_download(source: httpx.Response, name: str) -> StreamingResponse:
    """响应始终作为附件传输，HTML 等主动内容只能由受限预览组件按格式解释。"""
    return _DownloadResponse(source, name)
