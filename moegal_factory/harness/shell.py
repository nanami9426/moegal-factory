import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Annotated, Literal
from uuid import uuid4

import httpx
from pydantic import BaseModel, Field
from pydantic_ai.toolsets import FunctionToolset


class Execution(BaseModel):
    id: str
    command: str
    status: Literal["running", "completed", "failed", "interrupted"] = "running"
    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = None
    truncated: bool = False


class ShellTurn:
    def __init__(self, client: httpx.AsyncClient, owner, project, executions: list[Execution],
                 changed: Callable[[], Awaitable[None]]):
        self.client, self.project = client, project
        self.path = f"/turns/{owner}/{uuid4()}"
        self.executions, self.changed = executions, changed
        self.previous = {card.command: card for card in executions}
        self.started = False
        self.uncertain = False

    def tools(self):
        async def run_command(command: Annotated[str, Field(min_length=1, max_length=8192)]) -> dict:
            """在离线 Linux 沙箱的 /workspace 执行 Bash，可使用 Python 3.11。同一回复复用沙箱。"""
            if "\x00" in command:
                return {"status": "failed", "stderr": "命令不能包含空字符。"}
            if self.previous:
                if prior := self.previous.get(command):
                    return prior.model_dump(exclude={"id", "command"})
                return {"status": "interrupted", "stderr": "此轮已执行过命令。请根据已有结果回复，新增命令需要新一轮提问。"}
            if self.uncertain or len(self.executions) >= 16:
                return {"status": "failed", "stderr": "本轮执行已结束。"}
            card = Execution(id=str(uuid4()), command=command)
            self.executions.append(card)
            await self.changed()
            try:
                self.started = True
                r = await self.client.put(self.path + "/commands/" + card.id,
                                          json={"command": command, "project": self.project}, timeout=120)
                if r.is_success:
                    result = Execution.model_validate({**r.json(), "id": card.id, "command": command})
                    self.executions[-1] = card = result
                    self.uncertain = result.status in ("interrupted", "failed")
                else:
                    card.status = "failed"
                    card.stderr = {409: "沙箱或工作区正在使用。", 410: "本轮沙箱已关闭。",
                                   429: "沙箱执行次数已达上限。", 404: "项目不存在。"}.get(r.status_code, "沙箱不可用。")
                    self.uncertain = r.status_code >= 500
            except (httpx.RequestError, ValueError):
                self.uncertain = True
                card.status, card.stderr = "interrupted", "未收到确定的执行结果，请先核对工作区。"
            except asyncio.CancelledError:
                card.status = "interrupted"
                raise
            await self.changed()
            return card.model_dump(exclude={"id", "command"})

        return FunctionToolset([run_command], sequential=True, instructions=(
            "需要真实运行命令时使用 run_command。命令离线执行，每次从 /workspace 启动，最长 60 秒。"
            + ("工作区的增删改实时保存。首次执行后本轮使用命令访问项目文件。"
               if self.project else "这是临时环境，本次回复结束后所有文件都会清除。")
        ))

    async def close(self):
        if self.started:
            try:
                r = await self.client.delete(self.path, timeout=15)
                r.raise_for_status()
            except httpx.HTTPError:
                logging.getLogger(__name__).warning("Sandbox cleanup deferred to the server lease")
