"""按账号保存命令执行环境。选择和当前部署可用性分别判断。"""

from typing import Literal

import asyncpg

ExecutionEnvironment = Literal["sandbox", "windows"]
WINDOWS_COMMAND = "windows.shell"
COMMAND_KINDS = frozenset({"shell", WINDOWS_COMMAND})


def backend_environment(backend: str) -> ExecutionEnvironment:
    """按持久化路由标记任务的实际执行环境，不受账号偏好变化影响。"""
    return "windows" if backend == "native" else "sandbox"


def command_kind(environment: ExecutionEnvironment) -> str:
    return WINDOWS_COMMAND if environment == "windows" else "shell"


async def selected_environment(pool: asyncpg.Pool, owner: str) -> ExecutionEnvironment:
    """读取账号偏好。仅未设置时使用沙箱，环境暂不可用时保留原选择。

    Args:
        pool: Harness 的数据库连接池。
        owner: 登录账号的 ID。
    """
    saved = await pool.fetchval(
        "SELECT environment FROM user_execution_preferences WHERE user_id=$1", owner,
    )
    return "sandbox" if saved is None else saved


async def set_environment(
    pool: asyncpg.Pool,
    owner: str,
    environment: ExecutionEnvironment,
) -> None:
    """保存当前账号的选择，环境可用性由服务端单独报告。

    Args:
        pool: Harness 的数据库连接池。
        owner: 登录账号的 ID。
        environment: 用户明确选择的命令执行环境。
    """
    await pool.execute(
        """INSERT INTO user_execution_preferences (user_id, environment) VALUES ($1, $2)
           ON CONFLICT (user_id) DO UPDATE SET environment=EXCLUDED.environment""",
        owner, environment,
    )
