import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Literal
from uuid import uuid4

import httpx
from pydantic import BaseModel
from filesystem_service.contracts import WorkspaceError

from ..environment import ExecutionEnvironment
from ..jobs.windows import WindowsCommands
from ..workspaces.client import TurnAction


class Execution(BaseModel):
    execution_environment: ExecutionEnvironment = "sandbox"
    id: str
    command: str
    description: str = ""
    preamble: str | None = None
    status: Literal["running", "completed", "failed", "interrupted"] = "running"
    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = None
    truncated: bool = False

    def tool_result(self) -> dict:
        return self.model_dump(include={"execution_environment", "status", "stdout", "stderr", "exit_code", "truncated"})


class CommandTurn:
    """管理前台命令卡片、恢复去重、取消与每轮调用次数。

    Args:
        owner: 当前账号。
        project: 当前项目，普通聊天为 None。
        executions: 本轮已登记的命令卡片，恢复时复用已有结果。
        changed: 通知会话保存卡片变更。
        session_id: 当前会话编号。
        resuming: 是否正在从保存的进度继续回答。
    """

    environment: ExecutionEnvironment

    def __init__(
        self,
        owner: str,
        project: str | None,
        executions: list[Execution],
        changed: Callable[[], Awaitable[None]],
        *,
        session_id: str = "",
        resuming: bool = False,
    ) -> None:
        self.owner, self.project, self.session_id = owner, project, session_id
        self.executions, self.changed = executions, changed
        self.previous = {card.command: card for card in executions}
        self.resuming = resuming
        self.new_calls = 0
        self.started = False
        self.uncertain = False

    async def _dispatch(self, card: Execution) -> Execution:
        raise NotImplementedError

    async def execute(self, command: str, description: str = "") -> dict:
        if "\x00" in command:
            return {"status": "failed", "stderr": "命令不能包含空字符。"}
        if self.previous:
            if prior := self.previous.get(command):
                result = prior.tool_result()
                if self.resuming:
                    result["message"] = "这是恢复前保存的结果，不代表当前执行环境的状态。"
                return result
            if not self.resuming:
                return {"status": "interrupted", "stderr": "此轮已执行过命令。请根据已有结果回复，新增命令需要新一轮提问。"}
        if self.uncertain or self.new_calls >= 16:
            return {"status": "failed", "stderr": "本轮执行已结束。"}
        self.new_calls += 1
        card = Execution(
            id=str(uuid4()), command=command, description=description, execution_environment=self.environment,
        )
        self.executions.append(card)
        await self.changed()
        try:
            self.started = True
            card = await self._dispatch(card)
            self.executions[-1] = card
        except WorkspaceError as exc:
            card.status, card.stderr = "failed", str(exc)
        except (httpx.RequestError, OSError, ValueError):
            self.uncertain = True
            card.status, card.stderr = "interrupted", "未收到确定的执行结果，请先核对工作区。"
        except asyncio.CancelledError:
            card.status = "interrupted"
            raise
        await self.changed()
        return card.tool_result()


class ShellTurn(CommandTurn):
    """云端 Linux 沙箱，同一轮命令共享容器。

    Args:
        client: 已配置服务地址和令牌的沙箱客户端。
        owner: 当前账号。
        project: 要挂载的项目，普通聊天为 None。
        executions: 本轮已登记的命令卡片。
        changed: 通知会话保存卡片变更。
        session_id: 用于挂载普通聊天工作区和附件的会话编号。
        resuming: 是否正在从保存的进度继续回答。
        register: 首次派发前登记普通聊天目录，供删除会话时清理。
    """

    environment: ExecutionEnvironment = "sandbox"

    def __init__(
        self,
        client: httpx.AsyncClient,
        owner: str,
        project: str | None,
        executions: list[Execution],
        changed: Callable[[], Awaitable[None]],
        *,
        session_id: str = "",
        resuming: bool = False,
        register: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__(owner, project, executions, changed, session_id=session_id, resuming=resuming)
        self.client = client
        self.register = register
        self.path = f"/turns/{owner}/{uuid4()}"
        self.closed = False
        self._ready = False

    async def _submit(self, card: Execution) -> httpx.Response:
        """等待节点分配名额，始终使用同一命令 ID。

        Args:
            card: 已登记到当前轮次的命令记录。
        """
        url = self.path + "/commands/" + card.id
        body = {"command": card.command, "project": self.project}
        if self.session_id:
            body["session"] = self.session_id
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 300
        while True:
            response = await self.client.put(url, json=body, timeout=120)
            # 只有明确发生在命令登记前的冲突才带 Retry-After。重复提交和结果不明均不能自动重发。
            if response.status_code != 409:
                return response
            try:
                delay = int(response.headers.get("Retry-After", ""))
            except ValueError:
                return response
            if delay < 1 or delay > deadline - loop.time():
                return response
            await asyncio.sleep(delay)

    async def _dispatch(self, card: Execution) -> Execution:
        self._ready = False
        if self.closed:
            raise WorkspaceError(410, "本轮沙箱已关闭。")
        if self.register:
            await self.register()
            self.register = None
        r = await self._submit(card)
        if r.is_success:
            card = Execution.model_validate({
                **r.json(), "execution_environment": self.environment, "id": card.id,
                "command": card.command, "description": card.description, "preamble": card.preamble,
            })
            self.uncertain = card.status in ("interrupted", "failed")
            self._ready = card.status == "completed"
        else:
            card.status = "failed"
            if r.status_code == 410:
                self.closed = True
            card.stderr = {409: "沙箱请求冲突。", 410: "本轮沙箱已关闭。",
                           429: "沙箱执行次数已达上限。", 404: "工作区不存在。"}.get(r.status_code, "沙箱不可用。")
            if r.status_code == 409:
                try:
                    detail = r.json().get("detail")
                except (ValueError, AttributeError):
                    detail = None
                if isinstance(detail, str) and detail:
                    card.stderr = detail
            self.uncertain = r.status_code >= 500
        return card

    async def close(self) -> None:
        self.closed = True
        if self.started:
            try:
                r = await self.client.delete(self.path, timeout=15)
                r.raise_for_status()
            except httpx.HTTPError:
                logging.getLogger(__name__).warning("Sandbox cleanup deferred to the server lease")

    async def file_request(self, action: TurnAction, path: str, **fields: object) -> object:
        """在本轮已确认启动的前台沙箱内操作文件，不隐式开新沙箱或重试写入。

        Args:
            action: 文件工具动作。
            path: 当前工作区内的相对路径。
            **fields: 动作参数，如文本版本、字节范围或已校验的管理操作。
        """
        if self.closed or not self._ready or self.uncertain:
            raise WorkspaceError(410, "本轮沙箱未能启动或已关闭，不能继续操作工作区。")
        body = {
            **fields, "action": action, "path": path, "project": self.project, "session": self.session_id or None,
        }
        try:
            response = await self.client.post(self.path + "/files", json=body, timeout=45)
        except httpx.RequestError:
            raise WorkspaceError(503, "未收到沙箱文件操作结果，请先核对工作区。") from None
        if response.status_code == 410:
            self.closed = True
        try:
            data = response.json()
        except ValueError:
            raise WorkspaceError(503, "沙箱文件接口返回了无效响应。") from None
        if response.status_code != 200:
            detail = data.get("detail") if isinstance(data, dict) else None
            message = detail if isinstance(detail, str) and detail else "沙箱文件操作失败。"
            raise WorkspaceError(response.status_code, message)
        if action in ("delete_memory_file", "manage_file") and data != {}:
            raise WorkspaceError(503, "未收到沙箱文件操作结果，请先核对工作区。")
        return data

    async def read_image(self, path: str) -> bytes:
        if not self.started:
            raise WorkspaceError(404, "当前轮次尚未启动沙箱。")
        if self.closed or self.uncertain:
            raise WorkspaceError(410, "本轮沙箱已关闭。")
        try:
            response = await self.client.get(self.path + "/image", params={"path": path}, timeout=30)
        except httpx.RequestError:
            raise WorkspaceError(503, "暂时无法读取沙箱图片。") from None
        if not response.is_success:
            if response.status_code == 410:
                self.closed = True
            raise WorkspaceError(response.status_code, "沙箱图片不存在、不可读取或超过大小上限。")
        return response.content


class WindowsTurn(CommandTurn):
    """在本机启动前台 PowerShell，每条命令单独运行，工作目录保持不变。

    Args:
        windows: 当前 Harness 的 Windows 执行入口。
        owner: 当前账号。
        project: 项目编号，普通聊天为 None。
        executions: 当前轮次的命令卡片。
        changed: 卡片更新时持久化并通知前端。
        session_id: 普通聊天的工作目录标识。
        resuming: 是否在恢复一轮中断的回复。
    """

    environment: ExecutionEnvironment = "windows"

    def __init__(
        self,
        windows: WindowsCommands,
        owner: str,
        project: str | None,
        executions: list[Execution],
        changed: Callable[[], Awaitable[None]],
        *,
        session_id: str,
        resuming: bool,
    ) -> None:
        super().__init__(owner, project, executions, changed, session_id=session_id, resuming=resuming)
        self.windows = windows

    async def _dispatch(self, card: Execution) -> Execution:
        result = await self.windows.execute(
            self.owner, self.session_id, self.project, card.command, timeout=60,
        )
        if result["status"] == "timed_out":
            result["status"] = "failed"
            result["stderr"] = result["stderr"] or "本机命令已超时。"
        return Execution.model_validate({**card.model_dump(), **result})

    async def read_image(self, path: str) -> bytes:
        def read() -> bytes:
            return self.windows.workspace(self.owner, self.session_id, self.project).read_image(path)

        return await asyncio.to_thread(read)
