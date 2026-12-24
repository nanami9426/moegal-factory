"""按服务端登记的任务类型选择执行器，禁止隐式回退。"""

from collections.abc import Callable

import httpx

from .executors import JobExecutor
from .sandbox import SandboxExecutor


class ExecutorRegistry:
    """由 Harness 装配的执行器和任务类型映射。

    Args:
        sandbox: 获取当前 Sandbox 客户端的回调。未配置时禁用命令执行。
    """

    def __init__(self, sandbox: Callable[[], httpx.AsyncClient | None] | None = None) -> None:
        self._sandbox = sandbox
        self._backends: dict[str, JobExecutor] = {}
        self._routes: dict[str, str] = {}

    def register(self, backend: str, executor: JobExecutor, *, kinds: tuple[str, ...]) -> None:
        """为一组固定的非命令任务登记执行器，禁止覆盖内置沙箱或已有路由。

        Args:
            backend: 持久化的执行器标识，重启后须保持一致。
            executor: 已配置的执行器实例。
            kinds: 仅允许该执行器接收的任务类型。
        """
        if not backend.strip() or backend == "sandbox" or backend in self._backends:
            raise ValueError("执行器名称无效或已被占用。")
        if not kinds or any(not kind.strip() or kind == "shell" or kind in self._routes for kind in kinds):
            raise ValueError("任务类型无效或已被占用。")
        self._backends[backend] = executor
        self._routes.update(dict.fromkeys(kinds, backend))

    @property
    def enabled(self) -> bool:
        return bool(self._backends) or self.backend_for("shell") is not None

    def backend_for(self, kind: str) -> str | None:
        if kind == "shell":
            return "sandbox" if self._sandbox and self._sandbox() is not None else None
        return self._routes.get(kind)

    def resolve(self, backend: str, kind: str) -> JobExecutor | None:
        # 恢复旧任务时必须同时匹配原执行器和类型，禁止改派或在宿主机执行。
        if kind == "shell":
            if backend == "sandbox" and self._sandbox and (client := self._sandbox()) is not None:
                return SandboxExecutor(client)
            return None
        return self._backends.get(backend) if self._routes.get(kind) == backend else None
