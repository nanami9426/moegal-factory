"""按服务端登记的任务类型选择执行器，禁止隐式回退。"""

from collections.abc import Callable
from dataclasses import dataclass

import httpx

from ..environment import WINDOWS_COMMAND, ExecutionEnvironment
from .executors import JobExecutor
from .sandbox import SandboxExecutor


@dataclass(frozen=True)
class _Backend:
    executor: JobExecutor
    environment: ExecutionEnvironment
    allows: Callable[[str, str, str | None], bool] | None
    committed: Callable[[str, str], None] | None
    historical: frozenset[str]


class ExecutorRegistry:
    """由 Harness 装配的执行器和任务类型映射。

    Args:
        sandbox: 获取当前 Sandbox 客户端的回调。未配置时不提供云端命令。
    """

    def __init__(self, sandbox: Callable[[], httpx.AsyncClient | None] | None = None) -> None:
        self._sandbox = sandbox
        self._backends: dict[str, _Backend] = {}
        self._routes: dict[str, str] = {}

    def register(
        self,
        backend: str,
        executor: JobExecutor,
        *,
        kinds: tuple[str, ...],
        environment: ExecutionEnvironment | None = None,
        allows: Callable[[str, str, str | None], bool] | None = None,
        committed: Callable[[str, str], None] | None = None,
        historical: frozenset[str] = frozenset(),
    ) -> None:
        """为固定的任务类型登记执行器，禁止覆盖内置沙箱或已有路由。

        Args:
            backend: 持久化的执行器标识，重启后须保持一致。
            executor: 已配置的执行器实例。
            kinds: 仅允许该执行器接收的任务类型。
            environment: 执行位置。MCP 必须指定，旧执行器沿用各自原来的位置。
            allows: 根据任务类型、账号和项目限制新任务，历史查询仍按会话鉴权。
            committed: 任务状态成功落库后同步通知执行器，参数为任务编号和状态。
            historical: 仅用于恢复已有记录的原任务类型，不对新提交开放。
        """
        if not backend.strip() or backend == "sandbox" or backend in self._backends:
            raise ValueError("执行器名称无效或已被占用。")
        if environment is None:
            if backend.startswith("mcp."):
                raise ValueError("MCP 执行器必须指定执行环境。")
            environment = "windows" if backend == "native" else "sandbox"
        if environment not in ("sandbox", "windows") or (backend == "native" and environment != "windows"):
            raise ValueError("执行器的执行环境无效。")
        if backend != "native" and (WINDOWS_COMMAND in kinds or WINDOWS_COMMAND in historical):
            raise ValueError("本机命令只能交给 Windows 执行器。")
        if not (kinds or historical) or "shell" in historical or any(
            not kind.strip() or kind == "shell" or kind in self._routes for kind in kinds
        ):
            raise ValueError("任务类型无效或已被占用。")
        self._backends[backend] = _Backend(executor, environment, allows, committed, historical)
        self._routes.update(dict.fromkeys(kinds, backend))

    def allows(
        self, kind: str, owner: str, project: str | None, environment: ExecutionEnvironment = "sandbox",
    ) -> bool:
        backend = self.backend_for(kind)
        if backend is None:
            return False
        if backend == "sandbox":
            return environment == "sandbox"
        registered = self._backends[backend]
        return registered.environment == environment and (
            registered.allows is None or registered.allows(kind, owner, project)
        )

    def available(self, owner: str, project: str | None, environment: ExecutionEnvironment) -> bool:
        return self.allows("shell", owner, project, environment) or any(
            self.allows(kind, owner, project, environment) for kind in self._routes
        )

    def committed(self, backend: str, job_id: str, state: str) -> None:
        registered = self._backends.get(backend)
        if registered and registered.committed:
            registered.committed(job_id, state)

    @property
    def enabled(self) -> bool:
        return bool(self._backends) or self.backend_for("shell") is not None

    def backend_for(self, kind: str) -> str | None:
        if kind == "shell":
            return "sandbox" if self._sandbox and self._sandbox() is not None else None
        return self._routes.get(kind)

    def resolve(
        self,
        backend: str,
        kind: str,
        environment: ExecutionEnvironment,
    ) -> JobExecutor | None:
        # 重启后必须同时匹配提交时的执行器、任务类型和位置，禁止改派。
        if kind == "shell":
            if backend == environment == "sandbox" and self._sandbox and (client := self._sandbox()) is not None:
                return SandboxExecutor(client)
            return None
        registered = self._backends.get(backend)
        if registered and registered.environment == environment and (
            self._routes.get(kind) == backend or kind in registered.historical
        ):
            return registered.executor
        return None
