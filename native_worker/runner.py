"""本机进程边界。程序和参数只来自启动配置，任务数据只走标准输入。"""

import asyncio
import codecs
import json
import os
import subprocess
import sys
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

import anyio
from anyio.abc import ByteReceiveStream, Process

from .process import process_tree

MAX_REQUEST = 256 * 1024
MAX_REPLY = 1024 * 1024
_LOG_CHUNK = 8192


def _progress_event(
    text: str,
    on_progress: Callable[[int], None] | None,
    on_stage: Callable[[str, int, int], None] | None,
) -> bool:
    """只消费符合约定的单行进度事件，其他内容作为日志。

    Args:
        text: 完整的 stderr 行。
        on_progress: 接收百分比。
        on_stage: 接收阶段名、已完成数和总数。

    Returns:
        是否已经识别为进度事件。
    """
    if not text.lstrip().startswith("{"):
        return False
    try:
        event = json.loads(text)
    except (ValueError, RecursionError):
        return False
    if not isinstance(event, dict):
        return False
    if event.keys() == {"progress"}:
        percent = event["progress"]
        if type(percent) is int and 0 <= percent <= 100:
            if on_progress:
                on_progress(percent)
            return True
    if event.keys() == {"stage", "completed", "total"}:
        name, done, total = event["stage"], event["completed"], event["total"]
        if (
            isinstance(name, str) and 0 < len(name.strip()) <= 128 and "\x00" not in name
            and type(done) is int and type(total) is int and 0 <= done <= total
            and 1 <= total <= 1_000_000
        ):
            # JSON 转义的孤立代理项不能原样写入 PostgreSQL 的 UTF-8 字段。
            if on_stage:
                on_stage(name.strip().encode("utf-8", "replace").decode(), done, total)
            return True
    return False


async def _read_logs(
    stream: ByteReceiveStream,
    on_output: Callable[[str, str], None] | None,
    on_progress: Callable[[int], None] | None,
    on_stage: Callable[[str, int, int], None] | None,
) -> None:
    """按行识别 stderr 事件，超长行分块交付，避免无换行输出无限占用内存。

    Args:
        stream: 子进程的标准错误流。
        on_output: 接收普通日志的流名和文本。
        on_progress: 接收百分比。
        on_stage: 接收阶段名、已完成数和总数。
    """
    pending = bytearray()
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    continuation = False
    while True:
        try:
            pending.extend(await stream.receive(_LOG_CHUNK))
        except anyio.EndOfStream:
            break
        while (newline := pending.find(b"\n", 0, _LOG_CHUNK)) >= 0 or len(pending) >= _LOG_CHUNK:
            size = newline + 1 if newline >= 0 else _LOG_CHUNK
            text = decoder.decode(pending[:size], final=newline >= 0)
            del pending[:size]
            # 超长行中途即使碰巧出现合法 JSON，也只是日志片段。
            if continuation or newline < 0 or not _progress_event(text, on_progress, on_stage):
                if on_output:
                    on_output("stderr", text.replace("\x00", "\ufffd"))
            continuation = newline < 0
    tail = decoder.decode(pending, final=True)
    if tail and (continuation or not _progress_event(tail, on_progress, on_stage)) and on_output:
        on_output("stderr", tail.replace("\x00", "\ufffd"))


async def _read_reply(stream: ByteReceiveStream) -> bytes:
    output = bytearray()
    async for chunk in stream:
        if len(output) + len(chunk) > MAX_REPLY:
            raise ValueError("本机程序输出过长。")
        output.extend(chunk)
    return bytes(output)


async def _send_and_wait(process: Process, data: bytes) -> int:
    """在进程树绑定后发送任务，父进程结束时回收可能仍持有管道的子进程。"""
    assert process.stdin
    with process_tree(process):
        await process.stdin.send(data)
        await process.stdin.aclose()
        return await process.wait()


class NativeWorker:
    """运行登记过的本机程序，每个任务独占一个进程和临时目录。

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

    async def run(
        self,
        kind: str,
        data: bytes,
        *,
        cwd: Path | None = None,
        on_output: Callable[[str, str], None] | None = None,
        on_progress: Callable[[int], None] | None = None,
        on_stage: Callable[[str, int, int], None] | None = None,
    ) -> bytes:
        """发送单个 JSON 对象，返回有界的原始回执。取消时终止进程并等待退出。

        Args:
            kind: 已通过登记校验的任务类型。
            data: prepare 生成的 UTF-8 字节。
            cwd: 工作区根目录。未传入时使用本次任务的临时目录。
            on_output: 接收 stderr 的流名和普通日志。
            on_progress: 接收 stderr 上报的整数百分比。
            on_stage: 接收阶段名、已完成数和总数。
        """
        environment = {
            key: value for key, value in os.environ.items()
            if key.upper() in {"SYSTEMROOT", "WINDIR"}
        }
        # 清理中间文件可能耗时，交给 AnyIO 在线程中执行。
        async with anyio.TemporaryDirectory(prefix="moegal-native-") as directory:
            environment.update(TEMP=directory, TMP=directory, TMPDIR=directory)
            async with await anyio.open_process(
                self._tasks[kind],
                cwd=cwd or directory,
                env=environment,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                start_new_session=sys.platform != "win32",
            ) as process:
                assert process.stdout and process.stderr
                # 同时收发三条管道，避免程序先输出大量日志才读请求时双方互相等待。
                sender = asyncio.create_task(_send_and_wait(process, data))
                reply = asyncio.create_task(_read_reply(process.stdout))
                logs = asyncio.create_task(_read_logs(process.stderr, on_output, on_progress, on_stage))
                try:
                    code, output, _ = await asyncio.gather(sender, reply, logs)
                    if code != 0:
                        raise RuntimeError("本机程序异常退出。")
                    return output
                finally:
                    # 某一条管道失败时，gather 不会自动取消另外两条。
                    for task in (sender, reply, logs):
                        task.cancel()
                    await asyncio.gather(sender, reply, logs, return_exceptions=True)
                    if process.returncode is None:
                        with suppress(ProcessLookupError):
                            process.kill()
