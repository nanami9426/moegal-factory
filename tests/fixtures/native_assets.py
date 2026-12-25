"""只用于测试的本机处理器。按相对路径分块复制模型，生成预览图片和报告。"""

import json
import shutil
import sys
from pathlib import Path

from PIL import Image


def main() -> None:
    """验证工作区输入协议，向标准错误发送进度和日志，标准输出只写文件引用。"""
    request = json.load(sys.stdin.buffer)
    source, = request["inputs"]
    path = Path(source["path"])
    directory = Path(request["output_directory"])
    assert not path.is_absolute() and not directory.is_absolute()
    assert source["size"] == path.stat().st_size and source["version"]
    assert request["workspace"]["environment"] == "windows"
    assert directory.is_dir()

    sys.stderr.buffer.write('{"stage":"检查","completed":1,"total":2}\n复制模型\n'.encode())
    sys.stderr.buffer.flush()
    model, image, report = directory / "out.glb", directory / "预览.png", directory / "报告.md"
    with path.open("rb") as reader, model.open("xb") as writer:
        shutil.copyfileobj(reader, writer, length=1024 * 1024)
    Image.new("RGB", (8, 4), "blue").save(image)
    report.write_text(request["parameters"]["title"], encoding="utf-8")
    sys.stderr.buffer.write(b'{"progress":100}\n')
    reply = {
        "result": {
            "task": request["job_id"],
            "kind": request["workspace"]["kind"],
            "source": source["path"],
        },
        "outputs": [
            {"path": model.as_posix(), "role": "model"},
            {"path": image.as_posix(), "role": "preview"},
            {"path": report.as_posix(), "role": "report"},
        ],
    }
    sys.stdout.buffer.write(json.dumps(reply, ensure_ascii=False).encode())


if __name__ == "__main__":
    main()
