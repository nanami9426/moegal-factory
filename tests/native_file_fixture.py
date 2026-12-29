"""Rust 集成验证专用临时本机 Harness。仅通过父子进程标准流交付临时测试数据。"""

import asyncio
import json
import socket
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx
import uvicorn
from fastapi import FastAPI, Request, Response

from frontend.tests.dual_backend import serve
from moegal_factory.app import create_app
from moegal_factory.auth.routes import LOCAL_COOKIE
from moegal_factory.gateway import cloud_cookie_name
from tests.services import local_settings, sign_in


async def main() -> None:
    """使用真实 SQLite、版本下载、云端代理和模拟远端文件，绝不访问用户数据库。"""
    remote = FastAPI()
    cloud_owner, remote_token = str(uuid4()), uuid4().hex

    @remote.api_route("/api/cloud/workspaces/{workspace}/download", methods=["HEAD", "GET"])
    async def cloud(request: Request, workspace: str) -> Response:
        if (request.cookies.get("moegal_cloud_login") != remote_token
                or request.headers.get("x-moegal-user") != cloud_owner
                or request.query_params.get("as_user") != cloud_owner):
            return Response(status_code=401)
        if request.query_params["version"] != "v1" or request.query_params["path"] != "背景/scene #1.png":
            return Response(status_code=409)
        return Response(b"abc", media_type="application/octet-stream", headers={
            "Content-Disposition": "attachment; filename*=UTF-8''scene%20%231.png",
            "ETag": '"v1"',
        })

    with TemporaryDirectory(prefix="desktop-files-") as folder, socket.socket() as sock:
        async with serve(remote) as cloud_url:
            root = Path(folder)
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            origin = f"http://127.0.0.1:{port}"
            settings = local_settings(root, cloud_url=cloud_url)
            settings.server.port = port
            app = create_app(settings)
            async with app.router.lifespan_context(app):
                server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off", ws="none"))
                running = asyncio.create_task(server.serve(sockets=[sock]))
                try:
                    while not server.started:
                        if running.done():
                            await running
                            raise RuntimeError("测试服务启动失败")
                        await asyncio.sleep(.02)
                    async with httpx.AsyncClient(base_url=origin, trust_env=False) as api:
                        owner = await sign_in(api, True)
                        project = (await api.post("/workspaces", json={"name": "角色"})).raise_for_status().json()["id"]
                        file = settings.native.workspace_root / "projects" / owner / project / "角色 #1.png"
                        file.write_bytes(b"abc")
                        base = f"/workspaces/{project}"
                        version = (await api.get(base + "/file-info", params={"path": file.name})).json()["version"]
                        large = file.with_name("大模型 #2.blend")
                        with large.open("wb") as stream:
                            stream.write(b"start")
                            stream.seek(501 * 1024 * 1024 - 3)
                            stream.write(b"end")
                        large_version = (await api.get(base + "/file-info", params={"path": large.name})).json()["version"]
                        item = (await api.post(base + "/uploads?name=test.txt&size=3", content=b"abc")).raise_for_status().json()
                        auth = f"{LOCAL_COOKIE}={api.cookies[LOCAL_COOKIE]}; {cloud_cookie_name(cloud_url)}={remote_token}"
                        print(json.dumps({
                            "origin": origin, "project": project, "owner": owner, "auth": auth, "cloud": cloud_owner,
                            "version": version, "upload": item["id"], "large_version": large_version,
                        }), flush=True)
                        await asyncio.to_thread(sys.stdin.read)
                finally:
                    server.should_exit = True
                    await running


if __name__ == "__main__":
    asyncio.run(main())
