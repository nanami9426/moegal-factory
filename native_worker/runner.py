"""本机进程边界。程序和参数只来自启动配置，任务数据只走标准输入。"""

import json
import os
import subprocess
from collections.abc import Mapping
from tempfile import TemporaryDirectory
from typing import Any

import anyio

MAX_REQUEST = 256 * 1024
MAX_REPLY = 1024 * 1024


class NativeWorker:
    """运行登记过的本机程序，每个任务一个独立进程和临时工作目录。

    Args:
        tasks: Harness 启动时读取的任务类型到固定程序参数的映射。
    """

    def __init__(self, tasks: Mapping[str, tuple[str, ...]]) -> None:
        self._tasks = dict(tasks)

    @property
    def kinds(self) -> tuple[str, ...]:
        return tuple(self._tasks)

    def prepare(self, kind: str, payload: dict[str, Any]) -> bytes:
        """入队时和恢复排队记录时均校验类型及输入大小。

        Args:
            kind: 由服务端选定的任务类型。
            payload: 本次任务的 JSON 参数，不包含会话或服务凭证。
        """
        if kind == "shell" or kind not in self._tasks:
            raise ValueError("本机任务未登记。")
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
        if len(data) > MAX_REQUEST:
            raise ValueError("本机任务参数过长。")
        return data

    async def run(self, kind: str, data: bytes) -> bytes:
        """发送单个 JSON 对象，返回有界的原始回执。取消时终止进程并等待退出。

        Args:
            kind: 已通过登记校验的任务类型。
            data: prepare 生成的 UTF-8 字节。
        """
        environment = {
            key: value for key, value in os.environ.items()
            if key.upper() in {"SYSTEMROOT", "WINDIR", "TEMP", "TMP"}
        }
        with TemporaryDirectory(prefix="moegal-native-") as directory:
            async with await anyio.open_process(
                self._tasks[kind],
                cwd=directory,
                env=environment,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ) as process:
                try:
                    assert process.stdin and process.stdout
                    await process.stdin.send(data)
                    await process.stdin.aclose()
                    output = bytearray()
                    async for chunk in process.stdout:
                        if len(output) + len(chunk) > MAX_REPLY:
                            raise ValueError("本机程序输出过长。")
                        output.extend(chunk)
                    if await process.wait() != 0:
                        raise RuntimeError("本机程序异常退出。")
                    return bytes(output)
                finally:
                    # asyncio 取消等待不会自动结束操作系统进程。
                    if process.returncode is None:
                        try:
                            process.kill()
                        except ProcessLookupError:
                            pass
