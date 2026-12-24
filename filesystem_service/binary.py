"""普通工作区文件的元信息和分段下载。本机与云端共用同一套路径、句柄和响应规则。"""

import os
import re
import stat
from collections.abc import AsyncIterator, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from email.utils import formatdate
from typing import BinaryIO
from urllib.parse import quote

from fastapi import Request, Response
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool
from starlette.types import Receive, Scope, Send

from .contracts import FileInfo, WorkspaceError, file_role, make_file_info
from .files import WorkspaceFiles, file_errors, path_parts, safe_stat
from .images import MAX_SOURCE_BYTES


def _parts(files: WorkspaceFiles, path: str, *, allow_root: bool = False) -> list[str]:
    parts = path_parts(path, allow_root=allow_root)
    role = file_role(path)
    if role == "upload":
        raise WorkspaceError(403, "请使用上传附件接口读取原件。")
    if files.kind == "session" and role == "memory":
        raise WorkspaceError(403, "普通聊天没有项目记忆。")
    return parts


def file_info(files: WorkspaceFiles, path: str) -> FileInfo:
    """查询一个工作区文件或目录的元信息，不读取文件内容。

    Args:
        files: 已核对账号和工作区归属的文件访问入口。
        path: 文件或目录相对路径。
    """
    parts = _parts(files, path)
    with files.locked(), file_errors(), files.target(parts) as target:
        return make_file_info(path, safe_stat(target))


def list_files(files: WorkspaceFiles, path: str) -> list[FileInfo]:
    """获取可访问的子项，原件另由附件接口提供，项目记忆只读。

    Args:
        files: 已核对归属的工作区。
        path: 工作区内的目录，相对路径为空时列出根目录。
    """
    parts = _parts(files, path, allow_root=True)
    with files.locked(), file_errors(), files.target(parts) as target:
        if not stat.S_ISDIR(safe_stat(target).st_mode):
            raise WorkspaceError(422, "请选择目录。")
        entries = []
        with files.open_directory(target) as directory:
            for child in directory.iterdir():
                relative = "/".join([*parts, child.name])
                try:
                    child.name.encode("utf-8")
                    _parts(files, relative)
                    info = safe_stat(child)
                except (UnicodeError, WorkspaceError, FileNotFoundError):
                    continue
                entries.append(make_file_info(relative, info))
        return sorted(entries, key=lambda item: (item.kind, item.name.casefold()))


def _open_no_follow(path: str, flags: int) -> int:
    # Linux 额外拒绝末级软链接，防止文件在检查后被替换成阻塞读取的管道。
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))


def open_binary(files: WorkspaceFiles, path: str) -> BinaryIO:
    """在工作区锁内定位并打开普通文件。返回后释放锁，调用方负责关闭句柄。

    Args:
        files: 已核对归属的工作区。
        path: 文件相对路径，不接受目录和上传原件。
    """
    parts = _parts(files, path)
    with ExitStack() as opened:
        with files.locked(), file_errors(), files.target(parts) as target:
            before = safe_stat(target)
            if not stat.S_ISREG(before.st_mode):
                raise WorkspaceError(422, "请选择普通文件。")
            stream = opened.enter_context(open(target, "rb", opener=_open_no_follow))
            current = os.fstat(stream.fileno())
            if not stat.S_ISREG(current.st_mode) or current.st_nlink != 1:
                raise WorkspaceError(403, "工作区只支持普通文件。")
            # Windows 没有 O_NOFOLLOW。核对打开前后的文件身份，拒绝检查期间换入的文件。
            if not os.path.samestat(before, current) or not os.path.samestat(safe_stat(target), current):
                raise WorkspaceError(409, "文件已变更，请重新读取。")
        opened.pop_all()
        return stream


@dataclass(frozen=True)
class Download:
    """一次下载的状态与响应头，length 表示实际发送的字节数，HEAD 和 416 不发正文。"""

    status_code: int
    headers: dict[str, str]
    length: int


def _byte_range(value: str, size: int) -> tuple[int, int] | None:
    """解析单段字节区间，返回闭区间两端。无效、多段或超界时返回 None。

    Args:
        value: 请求的 Range 字段。
        size: 已打开的文件大小。
    """
    match = re.fullmatch(r"bytes=([0-9]*)-([0-9]*)", value.strip(), re.IGNORECASE)
    if not match or not size:
        return None
    first, last = match.groups()
    # 文件偏移量最多 64 位。将过大的数字截到仍超过此范围的 20 位，避免解析超长整数。
    def number(digits: str) -> int:
        return int(digits.lstrip("0")[:20] or "0")

    if first:
        start, end = number(first), min(number(last), size - 1) if last else size - 1
    else:
        start, end = max(0, size - number(last)), size - 1
    return (start, end) if start <= end else None


def prepare_download(
    stream: BinaryIO,
    path: str,
    headers: Mapping[str, str],
    *,
    method: str = "GET",
    preview: bool = False,
) -> Download:
    """从同一个句柄生成响应头并定位到请求起点。调用方持有句柄并负责关闭。

    Args:
        stream: open_binary 返回的文件句柄。
        path: 文件相对路径，提供文件名和媒体类型。
        headers: 客户端请求头，支持单段 Range 和 If-Range。
        method: GET 或 HEAD，后者只返回响应头。
        preview: 每次预览最多传输 32 MiB，完整下载不限制文件大小。
    """
    with file_errors():
        info = os.fstat(stream.fileno())
        item = make_file_info(path, info)
        size = info.st_size
        etag = f'"{item.version}"'
        modified = formatdate(info.st_mtime, usegmt=True)
        response = {
            "Accept-Ranges": "bytes",
            "ETag": etag,
            "Last-Modified": modified,
            "Content-Type": item.media_type or "application/octet-stream",
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(item.name, safe=""),
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        }
        ranges = [v for k, v in headers.items() if k.lower() == "range"]
        condition = next((v for k, v in headers.items() if k.lower() == "if-range"), None)
        status, start, length = 200, 0, size
        if ranges and condition in (None, etag, modified):
            bounds = _byte_range(",".join(ranges), size)
            if bounds is None:
                response["Content-Range"] = f"bytes */{size}"
                response["Content-Length"] = "0"
                return Download(416, response, 0)
            start, end = bounds
            status, length = 206, end - start + 1
            response["Content-Range"] = f"bytes {start}-{end}/{size}"
        response["Content-Length"] = str(length)
        if method.upper() == "HEAD":
            return Download(status, response, 0)
        if preview and length > MAX_SOURCE_BYTES:
            raise WorkspaceError(413, "单次预览最多读取 32 MiB，请分段读取或下载文件。")
        stream.seek(start)
        return Download(status, response, length)


async def read_chunks(stream: BinaryIO, length: int) -> AsyncIterator[bytes]:
    """只读取响应声明的字节数，防止后台继续写入时超出请求范围。

    Args:
        stream: 已定位到起点的句柄，迭代退出后关闭。
        length: prepare_download 计算的实际传输字节数。
    """
    with stream:
        while length:
            data = await run_in_threadpool(stream.read, min(length, 64 * 1024))
            if not data:
                raise OSError("文件在下载时被截断。")
            yield data
            length -= len(data)


class _FileResponse(StreamingResponse):
    """即使客户端在响应头阶段就断连，也要关闭还未开始迭代的文件。

    Args:
        stream: 已定位的只读文件句柄。
        download: 本次传输的状态、响应头和长度。
    """

    def __init__(self, stream: BinaryIO, download: Download) -> None:
        self._stream = stream
        super().__init__(
            read_chunks(stream, download.length), status_code=download.status_code, headers=download.headers,
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._stream.close()


def stream_response(stream: BinaryIO, path: str, request: Request, *, preview: bool = False) -> Response:
    """为已鉴权的普通文件或上传原件提供下载响应，并接管句柄关闭。

    Args:
        stream: 已经通过权限和类型检查的只读句柄。
        path: 文件相对路径或上传原件名。
        request: 网关接收到的 GET 或 HEAD 请求。
        preview: 是否限制本次传输的字节数。
    """
    try:
        download = prepare_download(stream, path, request.headers, method=request.method, preview=preview)
        if download.length:
            return _FileResponse(stream, download)
        stream.close()
        return Response(status_code=download.status_code, headers=download.headers)
    except BaseException:
        stream.close()
        raise


def binary_response(files: WorkspaceFiles, path: str, request: Request, preview: bool = False) -> Response:
    """按工作区访问策略打开普通文件并返回下载响应。

    Args:
        files: 已核对归属的工作区。
        path: 普通文件相对路径。
        request: GET 或 HEAD 下载请求。
        preview: 是否限制单次读取量。
    """
    return stream_response(open_binary(files, path), path, request, preview=preview)
