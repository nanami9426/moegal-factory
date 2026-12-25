"""仅供集成测试启动的本机子进程。读取 JSON，不访问文件或执行外部命令。"""

import json
import os
import sys
import time


def main() -> None:
    """回传进程号及收到的参数，可选等待或声明一个固定文件名的文本产物。"""
    payload = json.load(sys.stdin.buffer)
    if payload.get("progress"):
        sys.stderr.buffer.write('{"stage":"正在处理","completed":1,"total":4}\n'.encode())
        for index in range(20):
            sys.stderr.buffer.write(f"第 {index} 条日志\n".encode())
        sys.stderr.buffer.flush()
    if payload.get("wait"):
        time.sleep(30)
    output: dict[str, object] = {
        "result": {
            "pid": os.getpid(),
            "input": payload,
            "args": sys.argv[1:],
            "inherited_secret": "MOEGAL_TEST_SECRET" in os.environ,
        },
    }
    if payload.get("artifact"):
        output["artifacts"] = [{"name": "answer.txt", "content": "测试产物"}]
    sys.stdout.buffer.write(json.dumps(output).encode())


if __name__ == "__main__":
    main()
