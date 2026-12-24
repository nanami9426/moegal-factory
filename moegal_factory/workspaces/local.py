"""使用进程内文件服务访问 Windows 工作目录，不启动额外的监听端口。"""

import os
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

import httpx
from anyio import to_thread

from filesystem_service.app import create_app
from filesystem_service.local import LocalStorage
from filesystem_service.uploads import open_local_upload


class _OriginalStream(httpx.AsyncByteStream):
    """分块读取持有的原件句柄，读完、读取出错和提前退出都会关闭。

    Args:
        stream: 已通过文件服务路径检查的只读文件句柄。
    """

    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream
        self.size = os.fstat(stream.fileno()).st_size

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            remaining = self.size
            while remaining:
                data = await to_thread.run_sync(self._stream.read, min(remaining, 64 * 1024))
                if not data:
                    raise httpx.ReadError("本机文件在下载时被截断。")
                remaining -= len(data)
                yield data
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        self._stream.close()


class LocalClient(httpx.AsyncClient):
    """本机文件客户端，普通操作复用进程内接口，下载绕开 ASGI 响应整包缓冲。

    Args:
        root: 与本机文件服务共享的存储根目录。
        transport: 连接该服务实例的 ASGI 传输层。
        token: 进程内请求的随机凭证。
    """

    def __init__(self, root: Path, transport: httpx.ASGITransport, token: str) -> None:
        super().__init__(
            transport=transport,
            base_url="http://workspace.local",
            headers={"Authorization": f"Bearer {token}"},
            trust_env=False,
        )
        self._storage = LocalStorage(root)

    async def download(self, kind: str, owner: UUID, scope: UUID, name: str) -> httpx.Response:
        """持行锁时打开原件，返回与远端下载相同的异步响应。

        Args:
            kind: 已鉴权的普通聊天或项目。
            owner: 账号编号。
            scope: 会话或项目编号。
            name: 原件记录中的文件名。
        """
        file = await to_thread.run_sync(open_local_upload, self._storage, kind, owner, scope, name)
        try:
            stream = _OriginalStream(file)
            return httpx.Response(
                200,
                request=self.build_request("GET", f"/uploads/{kind}/{owner}/{scope}/file", params={"name": name}),
                headers={"Content-Type": "application/octet-stream", "Content-Length": str(stream.size)},
                stream=stream,
            )
        except BaseException:
            file.close()
            raise


@asynccontextmanager
async def local_client(root: Path) -> AsyncIterator[LocalClient]:
    """让文件工具和上传服务通过现有接口访问本机文件。

    Args:
        root: 本机工作目录的根路径，须与 Windows 命令执行器使用同一配置。

    Yields:
        通过 ASGI 直接调用本地文件服务的客户端，不发出网络请求。
    """
    token = secrets.token_urlsafe()
    service = create_app(root, token, local=True)
    async with service.router.lifespan_context(service), LocalClient(
        root, httpx.ASGITransport(app=service), token,
    ) as client:
        yield client
