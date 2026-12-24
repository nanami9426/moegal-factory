"""Windows 命令执行入口。前台命令和后台任务共享本机工作目录规则。"""

import asyncio
from collections.abc import Callable
from pathlib import Path
from threading import Lock
from uuid import UUID

from filesystem_service.contracts import WorkspaceError
from filesystem_service.files import WorkspaceFiles
from filesystem_service.local import LocalStorage
from native_worker.powershell import run_powershell
from ..workspaces.store import Workspaces


class WindowsCommands:
    """为前后台命令提供与本机文件工具和上传接口一致的工作目录。

    Args:
        root: Harness 所在机器的本机工作目录根路径。
        workspaces: 确认项目位置并登记普通聊天的目录。
    """

    def __init__(self, root: Path, workspaces: Workspaces) -> None:
        self.storage = LocalStorage(root)
        self.workspaces = workspaces

    def workspace(self, owner: str, session: str, project: str | None) -> WorkspaceFiles:
        """只用服务端身份和持久化编号构造路径，同项目的会话共享目录。

        Args:
            owner: 当前账号编号。
            session: 普通聊天使用的会话编号。
            project: 已校验归属的项目编号。
        """
        key = UUID(project or session)
        directory = self.storage.workspace("project" if project else "session", UUID(owner), key)
        return WorkspaceFiles(
            directory.parent.parent, str(UUID(owner)), key, Lock(), inline_uploads=True,
            kind="project" if project else "session",
        )

    async def execute(
        self,
        owner: str,
        session: str,
        project: str | None,
        command: str,
        *,
        timeout: float,
        on_output: Callable[[str, str], None] | None = None,
    ) -> dict:
        """在本机工作目录启动一次 PowerShell，目录只决定起点，不限制访问范围。

        Args:
            owner: 所属账号。
            session: 所属会话。
            project: 已校验的项目编号。
            command: 本轮请求的 PowerShell 脚本。
            timeout: 本次执行的秒数上限。
            on_output: 后台任务的增量日志接收器。
        """
        if project:
            files = await self.workspaces.open(owner, UUID(project))
            if files.execution_environment != "windows":
                raise WorkspaceError(409, "云端项目不能运行本机命令。")
        else:
            files = self.workspaces.session_files(owner, session, "windows")
            await files.prepare_session()
        cwd = await asyncio.to_thread(
            self.storage.workspace, "project" if project else "session", UUID(owner),
            UUID(project or session),
        )
        return await run_powershell(command, cwd, timeout=timeout, on_output=on_output)
