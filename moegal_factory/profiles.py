"""部署脚本和应用入口共享的配置选择逻辑，只依赖 Python 标准库。"""

import os
from pathlib import Path
from typing import Literal

ROOT = Path(__file__).resolve().parents[1]
Mode = Literal["local", "cloud"]


def local_database_path(value: str = "") -> Path:
    """解析本机库路径，开发脚本与 Harness 始终使用相同的默认目录。

    Args:
        value: 配置中的数据库文件路径。留空使用当前系统用户的数据目录。
    """
    if not value:
        if os.name == "nt":
            base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
        else:
            base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
        return base / "MoegalFactory" / "database" / "moegal.db"
    if value == ":memory:" or "://" in value or not value.strip():
        raise ValueError("database.path 需要指定本地磁盘上的 SQLite 文件。")
    path = Path(value).expanduser()
    if path.drive.startswith("\\\\"):
        raise ValueError("SQLite 工作库需要放在本地磁盘，不能使用网络共享路径。")
    return path if path.is_absolute() else ROOT / path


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
