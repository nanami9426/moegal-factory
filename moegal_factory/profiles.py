"""部署脚本和应用入口共享的配置选择逻辑，只依赖 Python 标准库。"""

from pathlib import Path
from typing import Literal

ROOT = Path(__file__).resolve().parents[1]
Mode = Literal["local", "cloud"]


def profile_path(mode: Mode | None = None) -> Path:
    """显式指定模式时绝不回退到其他配置，旧工作目录仍能直接运行。

    Args:
        mode: 启动参数指定的实例。省略时优先选择本机配置。
    """
    if mode is None:
        for name in ("harness.local.toml", "harness.toml", "harness.cloud.toml"):
            path = ROOT / name
            if path.is_file():
                return path
        mode = "local"
    return ROOT / f"harness.{mode}.toml"
