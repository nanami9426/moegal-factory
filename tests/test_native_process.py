"""用真实子进程验证登记程序的工作目录、日志协议及任务回收。"""

import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from native_worker.runner import MAX_REPLY, MAX_REQUEST, NativeWorker


def worker(script: str) -> NativeWorker:
    return NativeWorker({"test": (sys.executable, "-I", "-B", "-c", script)})


class NativeProcessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.cwd = Path(self.enterContext(TemporaryDirectory())) / "中文 [工作区]"
        self.cwd.mkdir()

    async def test_workspace_is_persistent_but_scratch_is_private_and_disposable(self) -> None:
        program = worker("""
import json, os, sys, tempfile
from pathlib import Path
payload = json.load(sys.stdin.buffer)
scratch = Path(tempfile.gettempdir())
assert all(os.environ[k] == str(scratch) for k in ('TEMP', 'TMP', 'TMPDIR'))
assert 'MOEGAL_TEST_SECRET' not in os.environ
(scratch / 'intermediate.bin').write_bytes(b'abc')
Path(payload['output']).write_bytes(Path(payload['input']).read_bytes())
print(json.dumps({'result': {'scratch': str(scratch)}}))
""")
        source = self.cwd / "user_upload" / "原件.bin"
        source.parent.mkdir()
        source.write_bytes(b"\0\xff")
        data = program.prepare("test", {"input": "user_upload/原件.bin", "output": "处理结果.bin"})
        with patch.dict(os.environ, MOEGAL_TEST_SECRET="private"):
            reply = await program.run("test", data, cwd=self.cwd)
        self.assertEqual((self.cwd / "处理结果.bin").read_bytes(), source.read_bytes())
        self.assertFalse(Path(json.loads(reply)["result"]["scratch"]).exists())

    async def test_only_valid_events_are_consumed_and_stdout_stays_separate(self) -> None:
        program = worker("""
import sys
sys.stderr.buffer.write(sys.stdin.buffer.read())
print('{"result":{"ok":true}}')
""")
        ordinary = [
            "加载\x00数据", "{", '{"progress":false}', '{"progress":-1}', '{"progress":101}',
            '{"progress":50.0}', '{"progress":50,"extra":1}',
            '{"stage":"无","completed":0,"total":0}', '{"stage":"无","completed":2,"total":1}',
            '{"stage":" ","completed":1,"total":1}', '{"stage":"无","completed":true,"total":1}',
            '{"stage":"无","completed":0,"total":1000001}',
            json.dumps({"stage": "x" * 129, "completed": 0, "total": 5}),
        ]
        events = [
            '{"progress":0}', '{"stage":" 检查 ","completed":1,"total":3}', '{"progress":42}',
            '{"progress":100}',
        ]
        data = "\r\n".join(ordinary + events).encode()
        logs: list[tuple[str, str]] = []
        progress: list[int] = []
        stages: list[tuple[str, int, int]] = []
        reply = await program.run(
            "test", data, cwd=self.cwd,
            on_output=lambda name, text: logs.append((name, text)),
            on_progress=progress.append,
            on_stage=lambda name, done, total: stages.append((name, done, total)),
        )
        self.assertEqual(json.loads(reply), {"result": {"ok": True}})
        self.assertEqual(progress, [0, 42, 100])
        self.assertEqual(stages, [("检查", 1, 3)])
        self.assertEqual(logs, [("stderr", line.replace("\x00", "\ufffd") + "\r\n") for line in ordinary])

    async def test_large_interleaved_output_before_reading_input_does_not_deadlock(self) -> None:
        program = worker(r"""
import sys
sys.stderr.buffer.write(('中' * 65536 + '{"progress":10}\n尾声').encode())
sys.stdout.buffer.write(b' ' * 262144)
sys.stdout.flush()
sys.stdin.buffer.read()
print('{"result":{}}')
""")
        logs: list[str] = []
        progress: list[int] = []
        async with asyncio.timeout(10):
            reply = await program.run(
                "test", b" " * (MAX_REQUEST - 2) + b"{}",
                on_output=lambda _, text: logs.append(text), on_progress=progress.append,
            )
        self.assertEqual(json.loads(reply), {"result": {}})
        self.assertFalse(progress)
        self.assertEqual("".join(logs), "中" * 65536 + '{"progress":10}\n尾声')
        self.assertLessEqual(max(map(len, logs)), 8192)

    async def test_failed_and_oversized_replies_stop_without_waiting_for_timeout(self) -> None:
        with self.assertRaises(FileNotFoundError):
            missing = NativeWorker({"test": (str(self.cwd / "missing.exe"),)})
            await missing.run("test", b"{}")
        with self.assertRaises(RuntimeError):
            await worker("import sys; sys.stdin.read(); sys.exit(2)").run("test", b"{}")
        program = worker(f"""
import sys, time
sys.stdout.buffer.write(b'x' * {MAX_REPLY + 1})
sys.stdout.flush()
time.sleep(30)
""")
        async with asyncio.timeout(10):
            with self.assertRaisesRegex(ValueError, "输出过长"):
                await program.run("test", b"{}")

    @unittest.skipUnless(sys.platform == "win32", "仅在 Windows 上验证作业对象")
    async def test_cancel_stops_child_and_cleans_up_scratch_after_live_log(self) -> None:
        import win32api
        import win32con
        import win32event

        program = worker("""
import json, os, subprocess, sys, time
sys.stdin.read()
child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(30)'])
print(json.dumps([child.pid, os.environ['TMP']]), file=sys.stderr, flush=True)
time.sleep(30)
""")
        ready: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(program.run(
            "test", b"{}", cwd=self.cwd, on_output=lambda _, text: ready.set_result(text),
        ))
        try:
            pid, directory = json.loads(await asyncio.wait_for(ready, timeout=10))
            self.assertTrue(Path(directory).is_dir())
            handle = win32api.OpenProcess(win32con.SYNCHRONIZE, False, pid)
            self.addCleanup(handle.Close)
            self.assertEqual(win32event.WaitForSingleObject(handle, 0), win32event.WAIT_TIMEOUT)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            code = await asyncio.to_thread(win32event.WaitForSingleObject, handle, 3000)
            self.assertEqual(code, win32event.WAIT_OBJECT_0)
            self.assertFalse(Path(directory).exists())
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
