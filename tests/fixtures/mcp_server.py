"""通过标准 MCP stdio 提供测试工具，工作目录由 Harness 选择。"""

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from fastmcp import Context, FastMCP
from PIL import Image

server = FastMCP("Factory test tools")


@server.tool
def peek(text: str = "") -> dict:
    """返回参数和当前工作区名称。"""
    return {"text": text, "workspace": Path.cwd().name}


@server.tool
async def echo(
    ctx: Context,
    text: str = "",
    numbers: list[int] | None = None,
    wait: bool = False,
    progress: bool = False,
    probe_child: bool = False,
) -> dict:
    """回传普通工具参数，可在运行中等待取消。

    Args:
        ctx: FastMCP 为本次调用提供的上下文。
        text: 测试文本。
        numbers: 测试数组。
        wait: 是否暂停以观察队列或取消。
        progress: 是否发送超过日志保留上限的记录和一条进度通知。
        probe_child: 是否启动一个短暂休眠的 Windows 子进程以验证取消清理。
    """
    await ctx.info("收到测试参数")
    if progress:
        for index in range(20):
            await ctx.info(f"第 {index} 条日志")
        await ctx.report_progress(1, 4, "正在处理")
    if probe_child:
        scratch = Path(tempfile.gettempdir())
        assert scratch.name.startswith("moegal-mcp-")
        assert all(Path(os.environ[name]) == scratch for name in ("TEMP", "TMP", "TMPDIR"))
        (scratch / "intermediate.bin").write_bytes(b"test")
        # 不在工具里主动终止子进程，由 SDK 的 Windows 作业对象回收。
        child = subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        await ctx.info(f"scratch={scratch}")
        await ctx.info(f"pid={child.pid}")
    if wait:
        await asyncio.sleep(60)
    return {
        "text": text,
        "numbers": numbers,
        "workspace": Path.cwd().name,
        "pid": os.getpid(),
        "args": sys.argv[1:],
        "inherited_secret": "MOEGAL_TEST_SECRET" in os.environ,
    }


@server.tool
def work(
    inputs: list[dict],
    output_directory: str,
    report: bool = False,
    forged: bool = False,
) -> dict:
    """返回 Harness 校验后的输入，可在指定目录中写入一份报告。

    Args:
        inputs: 已解析的工作区文件引用。
        output_directory: 相对输出目录。
        report: 是否写入并声明结果文件。
        forged: 模拟工具试图自行指定文件版本的无效回执。
    """
    if forged:
        return {"outputs": [{"path": "answer.txt", "version": "unverified"}]}
    result = {"workspace": Path.cwd().name, "inputs": inputs, "output_directory": output_directory}
    if report:
        path = Path(output_directory) / "answer.txt"
        path.write_text("测试产物", encoding="utf-8")
        result["outputs"] = [{"path": path.as_posix()}]
    return result


@server.tool
async def copy(
    ctx: Context,
    inputs: list[dict],
    output_directory: str,
    title: str,
) -> dict:
    """按相对路径分块复制测试模型，附带预览图片和报告。

    Args:
        ctx: 用于发送 MCP 日志和进度的本次调用上下文。
        inputs: 单个原件或普通文件的引用。
        output_directory: 已创建的工作区相对目录。
        title: 写入报告的文字。
    """
    source, = inputs
    path = Path(source["path"])
    directory = Path(output_directory)
    assert not path.is_absolute() and not directory.is_absolute()
    assert source["size"] == path.stat().st_size and source["version"]
    assert directory.is_dir()
    await ctx.report_progress(1, 2, "检查")
    await ctx.info("复制模型")
    model, image, report = directory / "out.glb", directory / "预览.png", directory / "报告.md"
    with path.open("rb") as reader, model.open("xb") as writer:
        shutil.copyfileobj(reader, writer, length=1024 * 1024)
    Image.new("RGB", (8, 4), "blue").save(image)
    report.write_text(title, encoding="utf-8")
    await ctx.report_progress(2, 2, "完成")
    return {
        "workspace": Path.cwd().name,
        "source": source["path"],
        "warnings": ["请检查预览"],
        "needs_review": True,
        "outputs": [
            {"path": model.as_posix(), "role": "model"},
            {"path": image.as_posix(), "role": "preview"},
            {"path": report.as_posix(), "role": "report"},
        ],
    }


if __name__ == "__main__":
    server.run(transport="stdio", show_banner=False)
