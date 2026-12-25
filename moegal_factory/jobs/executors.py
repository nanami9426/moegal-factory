"""后台任务的执行契约。调度器管理会话和持久化，执行器只处理已授权的任务。"""

from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from ..workspaces.tasks import WorkspaceTask
from .results import TaskResult


class TaskStage(BaseModel):
    """任务当前所在的处理阶段与累计完成数。"""

    model_config = ConfigDict(strict=True, extra="forbid")
    name: str = Field(min_length=1, max_length=128)
    completed: int = Field(ge=0)
    total: int = Field(ge=1)


class ExecutorSnapshot(TaskResult):
    """执行器可写入会话的状态字段。时间统一为 Unix 秒，结果限 JSON 对象。"""

    # 兼容沙箱附带的其他节点字段，仍只持久化共同契约中的内容。
    model_config = ConfigDict(extra="ignore")
    id: str | None = None
    state: str
    queued: bool = False
    created: float | None = None
    admitted: float | None = None
    started: float | None = None
    finished: float | None = None
    progress: int | None = Field(default=None, ge=0, le=100)
    stage: TaskStage | None = None
    log_tail: list[dict[str, JsonValue]] | None = None
    result: dict[str, JsonValue] | None = None


@dataclass(frozen=True)
class JobRequest:
    """每次与执行器通信时从同一份持久化记录构造的请求。

    Args:
        id: 稳定的任务编号，重试不能重复创建任务。
        owner: 经过身份校验的账号 ID。
        session_id: 发起任务的会话 ID。
        project: 已校验归属的项目 ID，普通会话为 None。
        kind: 工具在服务端指定的任务类型。
        description: 用于任务面板和历史查询的简短说明。
        payload: 由对应工具校验过的 JSON 参数，不包含模型密钥或原始提问。
        previous: 上次已持久化的执行器快照，首次提交时为空。
    """

    id: str
    owner: str
    session_id: str
    project: str | None
    kind: str
    description: str
    payload: dict[str, Any]
    previous: ExecutorSnapshot | None = None

    @property
    def workspace_task(self) -> WorkspaceTask | None:
        """仅新接口添加这层标记，旧程序的同名输入或目录参数原样传递。"""
        if self.payload.keys() == {"workspace_task"}:
            return WorkspaceTask.model_validate(self.payload["workspace_task"])
        return None


class ExecutorUnavailable(Exception):
    """执行器暂不可用或回执不确定，保留记录以便用原编号重试。"""


class JobRejected(Exception):
    """执行器明确拒绝请求，或已接收的任务不再存在。

    Args:
        result: 可保存并向用户展示的失败原因，提交失败时包含 phase=submit。
    """

    def __init__(self, result: dict[str, Any]) -> None:
        super().__init__(result)
        self.result = result


class JobExecutor(Protocol):
    """执行器返回带 state 的任务快照，终态可附带结构化 result。

    提交、查询和取消按同一任务编号幂等执行。回执丢失时抛出 ExecutorUnavailable，
    明确拒绝时抛出 JobRejected。日志返回 entries 和 truncated。
    """

    async def submit(self, job: JobRequest) -> dict: ...

    async def status(self, job: JobRequest) -> dict: ...

    async def cancel(self, job: JobRequest, *, discard: bool, submitting: bool) -> dict: ...

    async def logs(self, job: JobRequest, *, after: int, recent: bool, terminal: bool) -> dict: ...
