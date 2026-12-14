"""DeepSeek 独立 Search / Fetch 接口，不经过聊天模型和模型请求轨迹。"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from itertools import zip_longest
from typing import Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field, ValidationError

from ...config import Model

API_ROOT = "https://api.deepseek.com/v1/tools/"
TIMEOUT_SECONDS = 30
MAX_RETRIES = 2
MAX_RESULTS = 10
MAX_SUMMARY = 800
MAX_CONTENT = 30_000
HTTP_ERRORS = {
    400: "请检查搜索词或网址",
    401: "DeepSeek 密钥无效",
    402: "DeepSeek 余额不足",
    403: "该网页不允许读取",
    404: "未能读取网页正文",
    408: "联网请求超时",
    429: "联网请求过于频繁，请稍后再试",
    504: "联网请求超时",
}


def valid_url(url: str) -> bool:
    """仅接受带主机名且不含凭据的 HTTP(S) 链接。"""
    if not url or len(url) > 8192 or "\\" in url or any(c.isspace() or ord(c) < 32 for c in url):
        return False
    try:
        parsed = urlsplit(url)
        _ = parsed.port
        return parsed.scheme in {"http", "https"} and bool(parsed.hostname) and parsed.username is None
    except ValueError:
        return False


class WebError(Exception):
    """可以直接返回给模型和用户的错误，不包含上游响应、请求头或异常原文。"""


def _response_data(response: httpx.Response) -> dict[str, object]:
    """只解析成功的 JSON 对象，错误响应可能带有敏感信息。"""
    status = response.status_code
    if status != 200:
        reason = HTTP_ERRORS.get(status, "联网服务请求失败")
        raise WebError(f"{reason}（HTTP {status}）")
    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise WebError("联网服务返回了无效的数据")
    return data


class SearchHit(BaseModel):
    url: str
    title: str = ""
    summary: str = ""
    snippet: str = ""
    date: str | None = None


class _SearchResponse(BaseModel):
    results: list[SearchHit]


class WebSearchResult(BaseModel):
    results: list[SearchHit] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None


class WebFetchResult(BaseModel):
    url: str
    title: str = ""
    content: str = ""
    truncated: bool = False
    error: str | None = None


class DeepSeekWeb:
    """在所有会话之间共享连接池，分别限制搜索和抓取并发。

    Args:
        client: 只连接 DeepSeek 官方工具接口的已鉴权客户端。
    """

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client
        self._limits = {"search": asyncio.Semaphore(10), "fetch": asyncio.Semaphore(5)}

    async def _request(
        self,
        operation: Literal["search", "fetch"],
        payload: dict[str, str | int | bool],
    ) -> dict[str, object]:
        """把排队、请求和退避放入同一份超时预算。

        Args:
            operation: 固定的官方接口名，不能由模型指定请求地址。
            payload: 经过工具校验的搜索或抓取参数。
        """
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS):
                # 仅对可恢复的传输或服务错误退避。计费请求不跟随重定向。
                for attempt in range(MAX_RETRIES + 1):
                    delay = 2 ** attempt
                    try:
                        async with self._limits[operation]:
                            response = await self._client.post(operation, json=payload)
                    except httpx.TransportError as exc:
                        if attempt == MAX_RETRIES:
                            message = "联网请求超时" if isinstance(exc, httpx.TimeoutException) else "联网服务连接失败"
                            raise WebError(message) from None
                    except httpx.DecodingError:
                        raise WebError("联网服务返回了无效的数据") from None
                    else:
                        status = response.status_code
                        retryable = status in {408, 429} or 500 <= status < 600
                        if attempt == MAX_RETRIES or not retryable:
                            return _response_data(response)
                        wait = response.headers.get("Retry-After", "")
                        if wait.isdecimal() and len(wait) <= 9:
                            delay = max(delay, int(wait))
                    await asyncio.sleep(delay)
        except TimeoutError:
            raise WebError("联网请求超时") from None
        raise WebError("联网服务请求失败")

    async def _search_one(self, query: str) -> list[SearchHit] | str:
        try:
            data = await self._request("search", {"query": query, "count": MAX_RESULTS, "need_content": False})
            return _SearchResponse.model_validate(data).results
        except WebError as exc:
            return str(exc)
        except ValidationError:
            return "搜索结果格式异常"

    async def search(self, queries: list[str]) -> WebSearchResult:
        """并行查询，按排名交错取每组来源，保留单个查询失败时的其余结果。

        Args:
            queries: 已去重的搜索词，顺序决定同一排名下来源的次序。
        """
        groups = await asyncio.gather(*(self._search_one(q) for q in queries))
        warnings = [f"第 {i} 个搜索词查询失败，{g}" for i, g in enumerate(groups, 1) if isinstance(g, str)]
        if len(warnings) == len(groups):
            return WebSearchResult(error="，".join(warnings))
        result = WebSearchResult(warnings=warnings)
        seen: set[str] = set()
        for row in zip_longest(*(g for g in groups if isinstance(g, list))):
            for hit in row:
                if hit is None or hit.url in seen or not valid_url(hit.url):
                    continue
                seen.add(hit.url)
                hit.title = hit.title.strip()[:300] or hit.url
                hit.summary = (hit.summary.strip() or hit.snippet.strip())[:MAX_SUMMARY]
                hit.snippet = (hit.snippet.strip() or hit.summary)[:200]
                result.results.append(hit)
                if len(result.results) == MAX_RESULTS:
                    return result
        return result

    async def fetch(self, url: str) -> WebFetchResult:
        """让 DeepSeek 读取公开网页，向模型返回有长度限制的 Markdown。

        Args:
            url: 用户给出的公开链接或搜索结果中的网址。
        """
        if not valid_url(url):
            return WebFetchResult(url="", error="请提供不含用户名和密码的完整 HTTP(S) 网址")
        try:
            data = await self._request("fetch", {"url": url})
        except WebError as exc:
            return WebFetchResult(url=url, error=str(exc))
        content = data.get("content")
        if not isinstance(content, str) or not content.strip():
            return WebFetchResult(url=url, error="未能读取网页正文")
        title = data.get("title")
        return WebFetchResult(
            url=url,
            title=title.strip()[:300] if isinstance(title, str) else "",
            content=content[:MAX_CONTENT],
            truncated=len(content) > MAX_CONTENT,
        )


@asynccontextmanager
async def open_web(model: Model) -> AsyncIterator[DeepSeekWeb | None]:
    """仅复用官方 DeepSeek 路由的密钥，避免把中转站密钥发给其他服务。

    Args:
        model: 已校验的上游模型配置，与当前聊天选用的模型无关。
    """
    source = next((v for k, v in model.providers.items() if k.casefold() == "deepseek"), None)
    if source is None or not source.enabled:
        yield None
        return
    base = urlsplit(source.base_url)
    if (base.scheme != "https" or base.netloc.lower() not in {"api.deepseek.com", "api.deepseek.com:443"}
            or base.path not in {"", "/v1"}):
        yield None
        return
    async with httpx.AsyncClient(
        base_url=API_ROOT,
        headers={"Authorization": f"Bearer {source.api_key.get_secret_value().strip()}"},
        timeout=TIMEOUT_SECONDS,
        follow_redirects=False,
    ) as client:
        yield DeepSeekWeb(client)
