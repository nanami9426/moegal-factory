import secrets
import os
import stat
import urllib.request
import shutil
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from threading import Lock
from uuid import UUID
from weakref import WeakValueDictionary

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .binary import binary_response, file_info, list_files
from .contracts import DirectoryEntry, FileInfo, FileOperation, FileVersion, Kind, TextFile, WorkspaceError
from .config import Settings
from .files import WorkspaceFiles, file_errors, safe_stat
from .local import LocalStorage
from .operations import operate, upload_file
from .uploads import migrate_names, upload_folder, upload_router


class WriteText(BaseModel):
    path: str
    content: str
    expected_version: str | None


def create_app(
    root: Path | None = None,
    token: str | None = None,
    *,
    local: bool = False,
) -> FastAPI:
    """构建独立文件网关或供 Harness 直接调用的本机文件服务。

    Args:
        root: 外部项目卷或本机工作区根目录。独立运行时从配置文件读取。
        token: 服务端凭证。进程内调用使用一次性随机值。
        local: 使用与本机命令相同的项目和普通聊天目录布局。
    """
    if local and (root is None or not token):
        raise ValueError("本机工作区需要明确的根目录和进程内凭证。")
    storage = LocalStorage(root) if local and root is not None else None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.quota_url = ""
        if root is None or token is None:
            settings = Settings.load()
            app.state.root = settings.workspace_root
            app.state.token = settings.token
            app.state.quota_url, app.state.quota_token = settings.quota_url, settings.quota_token
            if settings.quota_url and not settings.workspace_root.is_mount():
                raise ValueError("Configured quota volume is not mounted")
        else:
            app.state.root = storage.root / "projects" if storage else root.resolve()
            app.state.token = token
        if not app.state.token:
            raise ValueError("Missing filesystem service token")
        if not storage:
            app.state.root.mkdir(parents=True, exist_ok=True)
            sessions = app.state.root / ".sessions"
            sessions.mkdir(mode=0o700, exist_ok=True)
            safe_stat(sessions)
            migrate_names(app.state.root, workspace)
        yield

    def authorize(authorization: str = Header(default="")):
        if not secrets.compare_digest(authorization.encode(), ("Bearer " + api.state.token).encode()):
            raise HTTPException(401, "Invalid service credential")

    api = FastAPI(lifespan=lifespan, dependencies=[Depends(authorize)])

    @api.get("/health")
    def health():
        return {"service": "filesystem", "capabilities": ["session_workspaces", "workspace_files"]}

    locks: WeakValueDictionary[tuple[Kind, UUID, UUID], Lock] = WeakValueDictionary()
    registry_lock = Lock()

    @api.exception_handler(WorkspaceError)
    async def error(_, exc):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    if storage:
        @api.exception_handler(OSError)
        async def local_error(_, exc: OSError) -> JSONResponse:
            # 例如某些 Windows 应用打开文件后会阻止删除，留给上层恢复机制重试。
            status = 404 if isinstance(exc, FileNotFoundError) else 503
            return JSONResponse({"detail": "无法访问本机文件，请检查文件是否存在或被占用。"}, status_code=status)

    def workspace(owner: UUID, scope: UUID, kind: Kind = "project") -> WorkspaceFiles:
        """按归属选择独立的锁、文件命名空间和沙箱租约。

        Args:
            owner: 账号编号。
            scope: 项目或普通聊天编号。
            kind: 由路由指定的工作区类型。
        """
        with registry_lock:
            lock = locks.setdefault((kind, owner, scope), Lock())
        base = api.state.root
        if storage:
            base = storage.directory(f"{kind}s")
        elif kind == "session":
            base = base / ".sessions"
            safe_stat(base)
        return WorkspaceFiles(
            base, str(owner), scope, lock, kind=kind,
            shared_storage=bool(api.state.quota_url), inline_uploads=storage is not None,
        )

    def apply_quota(kind: Kind, owner: UUID, scope: UUID) -> None:
        if api.state.quota_url:
            action = "quota" if kind == "project" else "session-quota"
            url = f"{api.state.quota_url}/{action}/{owner}/{scope}"
            request = urllib.request.Request(url, method="PUT", headers={
                "Authorization": "Bearer " + api.state.quota_token})
            try:
                with urllib.request.urlopen(request, timeout=5):
                    pass
            except OSError:
                raise WorkspaceError(503, "工作区配额设置失败。") from None

    def ensure(kind: Kind, owner: UUID, scope: UUID) -> Response:
        files = workspace(owner, scope, kind)
        with files.locked(), file_errors():
            if storage:
                storage.workspace(kind, owner, scope, create=True)
                return Response(status_code=204)
            files.check_active()
            safe_stat(files.root)
            parent = files.root / str(owner)
            parent.mkdir(mode=0o700, exist_ok=True)
            safe_stat(parent)
            target = parent / str(scope)
            target.mkdir(mode=0o700, exist_ok=True)
            safe_stat(target)
            apply_quota(kind, owner, scope)
        return Response(status_code=204)

    @contextmanager
    def upload_scope(kind: Kind, owner: UUID, scope: UUID) -> Iterator[None]:
        """上传预留和发布与工作区删除互斥，避免迟到的请求重建上传区。

        Args:
            kind: 项目或普通聊天。
            owner: 账号编号。
            scope: 目标工作区编号。
        """
        files = workspace(owner, scope, kind)
        # 原件独立挂载，无需等待前台沙箱释放。新聊天收件时可能还没有工作目录。
        with files.lock, file_errors():
            if kind == "project":
                files._path([])
                apply_quota(kind, owner, scope)
            else:
                files.check_active()
            yield

    api.state.workspace = workspace
    api.state.upload_scope = upload_scope
    api.include_router(upload_router(storage))

    def remove(kind: Kind, owner: UUID, scope: UUID) -> Response:
        files = workspace(owner, scope, kind)
        with files.locked(removing=True), file_errors():
            parent = files.root / str(owner)
            target = parent / str(scope)
            marker = files.root / ".removed" / str(owner) / str(scope)
            if storage:
                storage.directory(f"{kind}s", ".removed", str(owner), create=True)
                if not storage.check_file(marker):
                    marker.touch(exist_ok=False)
                storage.remove(kind, owner, scope)
                return Response(status_code=204)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch(exist_ok=True)
            originals = upload_folder(api.state.root, kind, owner, scope).parent
            if originals.exists():
                shutil.rmtree(originals)
            try:
                safe_stat(parent)
                safe_stat(target)
            except FileNotFoundError:
                return Response(status_code=204)
            if files.shared_storage:
                # A command may have removed directory permissions. Restore owner
                # traversal under the exclusive lease before the fd-safe rmtree.
                target.chmod(0o700)
                for folder, directories, _ in os.walk(target, followlinks=False):
                    for name in directories:
                        child = Path(folder) / name
                        info = child.lstat()
                        # Docker 创建的空挂载点归 root；网关可从父目录删除它。
                        if stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid():
                            child.chmod(0o700)
            shutil.rmtree(target)
        return Response(status_code=204)

    def bind(kind: Kind, base: str) -> None:
        """提供相同的工作区接口，权限由注册时确定的归属决定。

        Args:
            kind: 项目或普通聊天。
            base: 带 owner 和 scope 两个路径参数的固定前缀。
        """
        @api.put(base, status_code=204)
        def create(owner: UUID, scope: UUID) -> Response:
            return ensure(kind, owner, scope)

        @api.delete(base, status_code=204)
        def delete(owner: UUID, scope: UUID) -> Response:
            return remove(kind, owner, scope)

        @api.get(base + "/files")
        def listing(
            owner: UUID,
            scope: UUID,
            path: str = "",
            details: bool = False,
        ) -> list[FileInfo] | list[DirectoryEntry]:
            files = workspace(owner, scope, kind)
            try:
                if details:
                    return list_files(files, path)
                return files.list_directory(path)
            except WorkspaceError as exc:
                # 仅打开普通聊天面板时不必创建工作目录或申请配额。
                if exc.status == 404 and kind == "session" and path in {"", "."}:
                    return []
                raise

        @api.get(base + "/file-info")
        def info(owner: UUID, scope: UUID, path: str) -> FileInfo:
            return file_info(workspace(owner, scope, kind), path)

        @api.head(base + "/download")
        @api.get(base + "/download")
        def download(
            owner: UUID, scope: UUID, path: str, request: Request, preview: bool = False,
        ) -> Response:
            return binary_response(workspace(owner, scope, kind), path, request, preview=preview)

        @api.post(base + "/file-operations", status_code=204)
        def change(owner: UUID, scope: UUID, body: FileOperation) -> Response:
            operate(workspace(owner, scope, kind), body)
            return Response(status_code=204)

        @api.post(base + "/files", status_code=201)
        async def upload(owner: UUID, scope: UUID, path: str, size: int, request: Request) -> Response:
            await upload_file(workspace(owner, scope, kind), path, size, request)
            return Response(status_code=201)

        @api.get(base + "/file")
        def read(owner: UUID, scope: UUID, path: str) -> TextFile:
            return workspace(owner, scope, kind).read_file(path)

        @api.get(base + "/image")
        def image(owner: UUID, scope: UUID, path: str) -> Response:
            data = workspace(owner, scope, kind).read_image(path)
            return Response(data, media_type="application/octet-stream")

        @api.put(base + "/file")
        def write(owner: UUID, scope: UUID, body: WriteText) -> FileVersion:
            return workspace(owner, scope, kind).write_file(body.path, body.content, body.expected_version)

    bind("project", "/workspaces/{owner}/{scope}")
    bind("session", "/sessions/{owner}/{scope}")

    @api.delete("/workspaces/{owner}/{project}/memory-file", status_code=204)
    def delete_memory_file(owner: UUID, project: UUID, path: str, expected_version: str) -> Response:
        workspace(owner, project).delete_memory_file(path, expected_version)
        return Response(status_code=204)

    return api


app = create_app()
