"""Windows 桌面开发环境自检。只用标准库，让尚未创建虚拟环境的用户也能排错。"""

import json
import os
import shutil
import socket
import subprocess
from pathlib import Path

from .profiles import ROOT, local_database_path


def webview_version() -> str:
    """读取每用户或全机安装的 Microsoft Edge WebView2 Runtime 版本。"""
    import winreg

    key = r"SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
            try:
                with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | view) as handle:
                    version = winreg.QueryValueEx(handle, "pv")[0]
                    if version and version != "0.0.0.0":
                        return version
            except OSError:
                continue
    return ""


def command_version(*command: str | Path) -> str:
    """命令失败时返回空值，继续列出其余缺失项。

    Args:
        *command: 可执行文件及版本查询参数。
    """
    try:
        output = subprocess.check_output(
            command, stderr=subprocess.DEVNULL, timeout=15, text=True, errors="replace",
        )
        return next(iter(output.strip().splitlines()), "")
    except (OSError, subprocess.SubprocessError):
        return ""


def check_dependencies() -> bool:
    """逐项检查构建工具、运行时和当前仓库的开发依赖。"""
    programs = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
    vswhere = programs / "Microsoft Visual Studio/Installer/vswhere.exe"
    cpp = command_version(
        vswhere, "-products", "*", "-requires", "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
        "-property", "installationPath",
    ) or shutil.which("cl.exe")
    kits = programs / "Windows Kits/10/Lib"
    sdk = sorted(path.parents[2].name for path in kits.glob("*/um/x64/kernel32.lib"))
    modules = ROOT / "frontend/node_modules"
    checks = {
        "Rust (MSVC)": command_version("rustc", "--version"),
        "Cargo": command_version("cargo", "--version"),
        "Rustfmt": command_version("rustfmt", "--version"),
        "Clippy": command_version("cargo", "clippy", "--version"),
        "Visual C++": cpp,
        "Windows SDK": ", ".join(sdk),
        "WebView2": webview_version(),
        "Node.js": command_version("node", "--version"),
        "npm": command_version("npm.cmd", "--version"),
        "uv": command_version("uv", "--version"),
        "项目 Python": command_version(ROOT / ".venv/Scripts/python.exe", "--version"),
        "Tauri CLI": command_version("node", modules / "@tauri-apps/cli/tauri.js", "--version"),
    }
    try:
        checks["Tauri API"] = json.loads(
            (modules / "@tauri-apps/api/package.json").read_text(encoding="utf-8")
        )["version"]
    except (OSError, KeyError, ValueError):
        checks["Tauri API"] = ""
    good = True
    for name, version in checks.items():
        print("[正常]" if version else "[缺少]", name, version or "")
        good = good and bool(version)
    toolchain = command_version("rustup", "show", "active-toolchain")
    if toolchain and "windows-msvc" not in toolchain:
        print("[错误] 请使用 MSVC 版 Rust 工具链。")
        good = False
    return good


def check_ports(config: dict, healthy: bool) -> bool:
    """正常的既有服务可用于外部模式，空闲端口留给桌面进程。

    Args:
        config: 已检查运行模式的本机配置。
        healthy: 配置端口是否已运行本机 Harness。
    """
    server = config.get("server", {})
    host, port = server.get("host", "127.0.0.1"), server.get("port", 5000)
    print("SQLite", local_database_path(config.get("database", {}).get("path", "")))
    good = True
    for name, addr, number in (("Harness", host, port), ("Vite", "127.0.0.1", 5173)):
        try:
            with socket.create_connection((addr, number), timeout=1):
                pass
        except OSError:
            print(f"[空闲] {name} {addr}:{number}")
            continue
        if name == "Harness" and healthy:
            print(f"[运行] 本机 Harness {addr}:{number}，可以使用 --external-backend")
        else:
            print(f"[占用] {name} {addr}:{number}，请检查占用程序")
            good = False
    return good
