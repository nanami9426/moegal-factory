import secrets
import os
import stat
import urllib.request
import shutil
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock
from uuid import UUID
from weakref import WeakValueDictionary

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .contracts import WorkspaceError
from .config import Settings
from .files import WorkspaceFiles, file_errors, safe_stat
from .uploads import migrate_names, upload_folder, upload_router


class WriteText(BaseModel):
    path: str
    content: str
    expected_version: str | None


def create_app(root: Path | None = None, token: str | None = None) -> FastAPI:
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
            app.state.root = root.resolve()
            app.state.token = token
        if not app.state.token:
            raise ValueError("Missing filesystem service token")
        app.state.root.mkdir(parents=True, exist_ok=True)
        migrate_names(app.state.root, workspace)
        yield

    def authorize(authorization: str = Header(default="")):
        if not secrets.compare_digest(authorization.encode(), ("Bearer " + api.state.token).encode()):
            raise HTTPException(401, "Invalid service credential")

    api = FastAPI(lifespan=lifespan, dependencies=[Depends(authorize)])

    @api.get("/health")
    def health():
        return {"service": "filesystem"}

    locks: WeakValueDictionary[UUID, Lock] = WeakValueDictionary()
    registry_lock = Lock()

    @api.exception_handler(WorkspaceError)
    async def error(_, exc):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    def workspace(owner: UUID, project: UUID):
        with registry_lock:
            lock = locks.setdefault(project, Lock())
        return WorkspaceFiles(api.state.root, str(owner), project, lock, bool(api.state.quota_url))

    api.include_router(upload_router())
    base = "/workspaces/{owner}/{project}"

    def apply_quota(owner, project):
        if api.state.quota_url:
            url = f"{api.state.quota_url}/quota/{owner}/{project}"
            request = urllib.request.Request(url, method="PUT", headers={
                "Authorization": "Bearer " + api.state.quota_token})
            try:
                with urllib.request.urlopen(request, timeout=5):
                    pass
            except OSError:
                raise WorkspaceError(503, "项目配额设置失败。") from None

    @api.put(base, status_code=204)
    def ensure(owner: UUID, project: UUID):
        files = workspace(owner, project)
        with files.locked(), file_errors():
            if (files.root / ".removed" / str(owner) / str(project)).exists():
                raise WorkspaceError(410, "项目已删除。")
            safe_stat(files.root)
            parent = files.root / str(owner)
            parent.mkdir(exist_ok=True)
            safe_stat(parent)
            target = parent / str(project)
            target.mkdir(exist_ok=True)
            safe_stat(target)
            apply_quota(owner, project)
        return Response(status_code=204)

    def ensure_upload_project(owner, project):
        files = workspace(owner, project)
        files._path([])
        # 目录可能在上一次设置配额时已创建，发布前仍需确认 XFS 项目号。
        apply_quota(owner, project)

    api.state.ensure_upload_project = ensure_upload_project

    @api.delete(base, status_code=204)
    def remove(owner: UUID, project: UUID):
        files = workspace(owner, project)
        with files.locked(removing=True), file_errors():
            parent = files.root / str(owner)
            target = parent / str(project)
            marker = files.root / ".removed" / str(owner) / str(project)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch(exist_ok=True)
            originals = upload_folder(files.root, "project", owner, project).parent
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

    @api.get(base + "/files")
    def listing(owner: UUID, project: UUID, path: str = ""):
        return workspace(owner, project).list_directory(path)

    @api.get(base + "/file")
    def read(owner: UUID, project: UUID, path: str):
        return workspace(owner, project).read_file(path)

    @api.get(base + "/image")
    def image(owner: UUID, project: UUID, path: str):
        return Response(workspace(owner, project).read_image(path), media_type="application/octet-stream")

    @api.put(base + "/file")
    def write(owner: UUID, project: UUID, body: WriteText):
        return workspace(owner, project).write_file(body.path, body.content, body.expected_version)

    @api.delete(base + "/memory-file", status_code=204)
    def delete_memory_file(owner: UUID, project: UUID, path: str, expected_version: str) -> Response:
        workspace(owner, project).delete_memory_file(path, expected_version)
        return Response(status_code=204)

    return api


app = create_app()
