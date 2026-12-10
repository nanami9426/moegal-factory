import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Literal
from uuid import uuid4

import httpx
from pydantic import BaseModel
from filesystem_service.contracts import WorkspaceError


class Execution(BaseModel):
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
        return self.model_dump(include={"status", "stdout", "stderr", "exit_code", "truncated"})


class ShellTurn:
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
    ) -> None:
        self.client, self.project = client, project
        self.session_id = session_id
        self.path = f"/turns/{owner}/{uuid4()}"
        self.executions, self.changed = executions, changed
        self.previous = {card.command: card for card in executions}
        self.resuming = resuming
        self.new_calls = 0
        self.started = False
        self.uncertain = False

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

    async def execute(self, command: str, description: str = "") -> dict:
        if "\x00" in command:
            return {"status": "failed", "stderr": "命令不能包含空字符。"}
        if self.previous:
            if prior := self.previous.get(command):
                result = prior.tool_result()
                if self.resuming:
                    result["message"] = "这是恢复前保存的结果，不代表当前沙箱状态。"
                return result
            if not self.resuming:
                return {"status": "interrupted", "stderr": "此轮已执行过命令。请根据已有结果回复，新增命令需要新一轮提问。"}
        if self.uncertain or self.new_calls >= 16:
            return {"status": "failed", "stderr": "本轮执行已结束。"}
        self.new_calls += 1
        card = Execution(id=str(uuid4()), command=command, description=description)
        self.executions.append(card)
        await self.changed()
        try:
            self.started = True
            r = await self._submit(card)
            if r.is_success:
                result = Execution.model_validate({**r.json(), "id": card.id, "command": command,
                                                  "description": description, "preamble": card.preamble})
                self.executions[-1] = card = result
                self.uncertain = result.status in ("interrupted", "failed")
            else:
                card.status = "failed"
                card.stderr = {409: "沙箱请求冲突。", 410: "本轮沙箱已关闭。",
                               429: "沙箱执行次数已达上限。", 404: "项目不存在。"}.get(r.status_code, "沙箱不可用。")
                if r.status_code == 409:
                    try:
                        detail = r.json().get("detail")
                    except (ValueError, AttributeError):
                        detail = None
                    if isinstance(detail, str) and detail:
                        card.stderr = detail
                self.uncertain = r.status_code >= 500
        except (httpx.RequestError, ValueError):
            self.uncertain = True
            card.status, card.stderr = "interrupted", "未收到确定的执行结果，请先核对工作区。"
        except asyncio.CancelledError:
            card.status = "interrupted"
            raise
        await self.changed()
        return card.tool_result()

    async def close(self):
        if self.started:
            try:
                r = await self.client.delete(self.path, timeout=15)
                r.raise_for_status()
            except httpx.HTTPError:
                logging.getLogger(__name__).warning("Sandbox cleanup deferred to the server lease")

    async def read_image(self, path: str) -> bytes:
        if not self.started:
            raise WorkspaceError(404, "当前轮次尚未启动沙箱。")
        try:
            response = await self.client.get(self.path + "/image", params={"path": path}, timeout=30)
        except httpx.RequestError:
            raise WorkspaceError(503, "暂时无法读取沙箱图片。") from None
        if not response.is_success:
            raise WorkspaceError(response.status_code, "沙箱图片不存在、不可读取或超过大小上限。")
        return response.content
