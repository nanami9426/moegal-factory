"""本机工作台与 Windows 宿主之间的文件授权，只解析目标，不调用系统程序。"""

import hmac
import json
import mmap
import os
import re
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from filesystem_service.contracts import WorkspaceError
from .auth.routes import CurrentUser
from .gateway import cloud_cookie_name
from .workspaces.local import LocalClient
from .workspaces.uploads import UploadScope

router = APIRouter()


class DesktopBridge:
    """每次本机启动产生新的配对信息，只在 Windows 当前登录会话的内存中共享。

    Args:
        root: 本机工作区总目录，供宿主独立检查解析结果。
        port: 此进程实际绑定的本机服务端口。
        cloud_url: 可选云端入口，只向宿主指明应使用的 Cookie 名。
    """

    def __init__(self, root: Path, port: int, cloud_url: str) -> None:
        self.id = secrets.token_hex(16)
        self.key = secrets.token_hex(32)
        self.root = root.absolute()
        self.port = port
        self.cloud_cookie = cloud_cookie_name(cloud_url) if cloud_url else None

    def proof(self, challenge: str) -> str:
        """对宿主随机数提供进程身份证明，不把配对密钥交给网页。"""
        return hmac.digest(self.key.encode("ascii"), challenge.encode("ascii"), "sha256").hex()

    @contextmanager
    def publish(self) -> Iterator["DesktopBridge"]:
        """映射仅在本机服务存活期间存在，崩溃后由 Windows 释放。"""
        data = json.dumps({
            "port": self.port, "root": str(self.root), "key": self.key, "cloud_cookie": self.cloud_cookie,
        }, ensure_ascii=False).encode("utf-8")
        if os.name != "nt" or len(data) >= 65536:
            raise OSError("无法启用桌面文件通道。")
        with mmap.mmap(-1, 65536, tagname="Local\\Moegal.Files." + self.id) as shared:
            shared.write(data + b"\0")
            yield self


class FileTarget(BaseModel):
    """只允许相对路径或附件编号。工作区类型、归属、文件状态均由服务端核对。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    collection: Literal["workspaces", "sessions"]
    id: UUID
    kind: Literal["file", "directory", "upload"]
    path: str = Field(default="", max_length=32767)
    version: str | None = Field(default=None, min_length=1, max_length=128)
    upload_id: UUID | None = None


@router.post("/auth/desktop-file", include_in_schema=False)
async def resolve_native_file(
    body: FileTarget,
    request: Request,
    user: CurrentUser,
    x_moegal_desktop: str = Header(""),
) -> dict[str, str]:
    """为配对的 Windows 主进程定位本机文件。只返回相对于受信任根目录的路径。

    Args:
        body: 当前项目、会话及文件的结构化引用。
        request: 本机服务和本次请求的登录状态。
        user: 已按登录 Cookie、账号编号验证的本机用户。
        x_moegal_desktop: 系统宿主从本次启动的内存映射中获得的配对密钥。
    """
    state = request.app.state
    bridge: DesktopBridge | None = getattr(state, "desktop_bridge", None)
    if (not bridge or not state.runtime or state.runtime.mode != "local"
            or not re.fullmatch("[a-f0-9]{64}", x_moegal_desktop)
            or not secrets.compare_digest(x_moegal_desktop, bridge.key)):
        raise HTTPException(403, "请从已配对的本机桌面打开文件。")

    if body.collection == "sessions":
        files = await state.sessions.workspace_for_session(user.id, body.id, "windows")
    else:
        files = await state.workspaces.open(user.id, body.id)
    if not isinstance(files.client, LocalClient) or files.execution_environment != "windows":
        raise WorkspaceError(403, "只允许访问本机工作区。")

    name, version = body.path, body.version
    if body.kind == "upload":
        if not body.upload_id or name or version:
            raise WorkspaceError(422, "原件必须仅通过附件编号访问。")
        scope = UploadScope(user.id, files.kind, str(files.workspace_id), "windows")
        name, source = await state.sessions.uploads.resource(scope, body.upload_id, "file", method="HEAD")
        try:
            version = source.headers["etag"].strip('"')
        finally:
            await source.aclose()
    elif body.upload_id is not None:
        raise WorkspaceError(422, "普通文件和目录不能使用附件编号。")

    target = await files.client.native_path(
        files.kind, UUID(files.owner), files.workspace_id, name,
        directory=body.kind == "directory", version=version, upload=body.kind == "upload",
    )
    try:
        relative = target.absolute().relative_to(bridge.root)
    except ValueError:
        raise WorkspaceError(403, "文件不在本机工作区内。") from None
    return {"path": relative.as_posix()}
