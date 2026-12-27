from pathlib import Path

from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import FileResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope


class WebUI(StaticFiles):
    def __init__(self, directory: Path):
        super().__init__(directory=directory, html=True)
        self.index = directory / "index.html"

    async def get_response(self, path: str, scope: Scope) -> Response:
        try:
            return await super().get_response(path, scope)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            parts = scope["path"].strip("/").split("/")
            # API 和缺失的静态资源保留原响应，不能用 HTML 掩盖错误。
            if parts[0] in {"api", "auth", "chat", "models", "sessions", "tasks", "workspaces", "uploads", "assets", "fonts"}:
                raise
            if parts[0] in {"local", "cloud"}:
                parts = parts[1:]
                if not parts:
                    return FileResponse(self.index)
            match parts:
                case ["profile"] | ["settings"] | ["settings", "profile" | "models" | "execution"]:
                    return FileResponse(self.index)
                case ["c", _] | ["g", _] | ["g", _, "c", _]:
                    return FileResponse(self.index)
            if "text/html" in Headers(scope=scope).get("accept", "") and "." not in parts[-1]:
                return FileResponse(self.index, status_code=404)
            raise
