import argparse
import asyncio
import sys
from pathlib import Path

import uvicorn

from .app import create_app
from .config import Settings

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="启动独立的 Moegal Harness")
    parser.add_argument("--mode", choices=("local", "cloud"))
    parser.add_argument("--config", type=Path)
    parser.add_argument("--api-only", action="store_true")
    parser.add_argument("--desktop", action="store_true", help="使用桌面宿主的私有进程管道")
    options = parser.parse_args()
    settings = Settings.load(options.mode, path=options.config)
    if options.api_only:
        if not settings.runtime:
            parser.error("--api-only 需要指定 runtime.mode。")
        settings.runtime.web = False
    if options.desktop:
        from .desktop import serve

        # 控制管道只传递协议消息，第三方库的打印转入进程日志。
        output, sys.stdout = sys.stdout, sys.stderr
        asyncio.run(serve(settings, output))
    else:
        server = settings.server
        uvicorn.run(
            create_app(settings), host=server.host, port=server.port,
            proxy_headers=not (settings.runtime and settings.runtime.mode == "local"),
        )
