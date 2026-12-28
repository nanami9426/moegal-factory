"""Manage a Moegal checkout with Python 3.11+ (standard library only)."""
import argparse
import csv
import hashlib
import http.client
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
FS = ROOT / "filesystem_service"
WEB = ROOT / "frontend"
LOCAL = ROOT / ".local"
PROJECTS = {"harness": ROOT, "filesystem": FS, "sandbox": ROOT / "sandbox_service"}
ACCOUNTS = {"harness": "moegal-harness", "filesystem": "moegal-files"}


def config_file(role: str, mode: str | None = None) -> Path:
    if role == "harness":
        from moegal_factory.profiles import profile_path
        return profile_path(mode)
    return PROJECTS[role] / f"{role}.toml"


def run(*args, cwd=ROOT, **kwargs):
    return subprocess.run(args, cwd=cwd, check=True, **kwargs)


def executable(name):
    path = shutil.which(name)
    if not path:
        raise ValueError(f"缺少 {name}，请按 README 安装后重试")
    return path


def initialize(role: str, mode: str | None = None) -> None:
    path = config_file(role, mode)
    private_paths = [path]
    local = path.name == "harness.local.toml"
    if role == "harness" and not local:
        ssh_dir = LOCAL / "ssh"
        ssh_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        private_paths.append(ssh_dir)
        if (ssh_dir / "id_ed25519").exists():
            private_paths.append(ssh_dir / "id_ed25519")
    example = path.with_suffix(".example.toml")
    if local:
        example = ROOT / "harness.example.toml"
    template = example.read_text(encoding="utf-8")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(template.replace("GENERATE_ON_INIT", secrets.token_urlsafe(32)))
    except FileExistsError:
        pass
    if os.name == "nt":
        result = run("whoami", "/user", "/fo", "csv", "/nh", capture_output=True)
        sid = next(csv.reader([result.stdout.decode(errors="replace").strip()]))[-1]
        for private in private_paths:
            inherit = "(OI)(CI)" if private.is_dir() else ""
            run("icacls", private, "/inheritance:r", "/grant:r", f"*{sid}:{inherit}F",
                f"*S-1-5-18:{inherit}F", stdout=subprocess.DEVNULL)
    print(f"配置文件 {path}")
    dependencies = ["uv", "node", "npm"] if local else ["uv", "ssh"] if role == "harness" else ["uv"]
    for name in dependencies:
        found = shutil.which(name) or "未找到"
        print(f"{name}: {found}")


def read_config(role: str, mode: str | None = None, *, path: Path | None = None) -> dict:
    path = path or config_file(role, mode)
    if not path.is_file():
        suffix = f" --mode {mode}" if mode else ""
        raise ValueError(f"请先运行 python deploy.py {role} init{suffix}，填写 {path}")
    with path.open("rb") as stream:
        config = tomllib.load(stream)
    if role == "filesystem":
        from filesystem_service.config import Settings
        Settings.load()
    elif role == "sandbox":
        from sandbox_service.config import Settings
        Settings.load()
    else:
        expected = mode or {"harness.local.toml": "local", "harness.cloud.toml": "cloud"}.get(path.name)
        runtime = config.get("runtime")
        if runtime is not None and (not isinstance(runtime, dict) or runtime.get("mode") not in ("local", "cloud")):
            raise ValueError(f"{path} 的 runtime.mode 应为 local 或 cloud")
        if expected and (not runtime or runtime.get("mode") != expected):
            raise ValueError(f"{path} 的 runtime.mode 应为 {expected}")
        database = config.get("database", {})
        if runtime and runtime["mode"] == "local":
            from moegal_factory.profiles import local_database_path

            if database.get("dsn") or database.get("test_dsn"):
                raise ValueError(f"{path} 的本机模式使用 SQLite，请将 dsn 和 test_dsn 换成 path。")
            local_database_path(database.get("path", ""))
        elif database.get("path") or not database.get("dsn") or "CHANGE_ME" in database["dsn"]:
            raise ValueError(f"请在 {path} 填入真实数据库连接串")
    return config


def prepare_web() -> str:
    """复用已经按锁文件安装的前端依赖，开发模式无需先构建 dist。"""
    npm = executable("npm.cmd" if os.name == "nt" else "npm")
    LOCAL.mkdir(exist_ok=True)
    lock = (WEB / "package-lock.json").read_bytes()
    dependencies = hashlib.sha256(lock + (WEB / "package.json").read_bytes())
    installed = LOCAL / "npm.sha256"
    if not (WEB / "node_modules").is_dir() or not installed.exists() or installed.read_text() != dependencies.hexdigest():
        run(npm, "ci", "--include=dev", cwd=WEB)
        installed.write_text(dependencies.hexdigest())
    return dependencies.hexdigest()


def build_web() -> None:
    digest = hashlib.sha256(prepare_web().encode())
    inputs = [item for item in WEB.iterdir() if item.is_file()]
    for directory in ("src", "public"):
        inputs.extend((WEB / directory).rglob("*"))
    for item in sorted(inputs):
        if item.is_file():
            digest.update(str(item.relative_to(WEB)).encode())
            digest.update(item.read_bytes())
    built = LOCAL / "web.sha256"
    if not (WEB / "dist/index.html").is_file() or not built.exists() or built.read_text() != digest.hexdigest():
        run(executable("npm.cmd" if os.name == "nt" else "npm"), "run", "build", cwd=WEB)
        built.write_text(digest.hexdigest())


def prepare(
    role: str,
    system_service: bool = False,
    *,
    mode: str | None = None,
    web: bool = True,
) -> Path:
    """按平台准备依赖，防止 WSL 和 Windows 共用 Python 环境。

    Args:
        role: Harness、Filesystem 或 Sandbox。
        system_service: 为 Linux 常驻服务安装。
        mode: Harness 配置的运行模式。
        web: 是否需要构建 WebUI。
    """
    directory = PROJECTS[role]
    venv = directory / ".venv"
    if role == "harness" and mode:
        if sys.platform == "linux" and str(directory).startswith("/mnt/") and not system_service:
            venv = Path.home() / ".local/share/moegal-factory" / f"{mode}-venv"
        elif mode == "cloud":
            venv = LOCAL / f"cloud-{sys.platform}-venv"
    env = dict(os.environ, UV_PROJECT_ENVIRONMENT=str(venv))
    if system_service:
        env["UV_PYTHON_INSTALL_DIR"] = str(directory / ".local/python")
    version = sys.executable if (3, 11) <= sys.version_info[:2] <= (3, 14) else "3.14"
    extra = ["--no-dev"] if mode == "cloud" else []
    run(executable("uv"), "sync", "--locked", "--project", directory, "--python", version, *extra, env=env)
    if role == "harness" and web:
        build_web()
    return venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def http_status(
    host: str,
    port: int | None,
    route: str,
    token: str = "",
    https: bool = False,
    *,
    service: str = "",
) -> int:
    """检查 HTTP 状态和工作区节点能力，识别仍使用临时目录的旧版服务。

    Args:
        host: 服务地址。
        port: 服务端口，省略时采用协议默认值。
        route: 健康检查路径。
        token: 内部服务凭证。
        https: 是否通过 HTTPS 访问。
        service: 需要核对能力的节点，取 sandbox、filesystem 或空字符串。
    """
    connection = (http.client.HTTPSConnection if https else http.client.HTTPConnection)(host, port, timeout=3)
    try:
        headers = {"Authorization": "Bearer " + token} if token else {}
        connection.request("GET", route, headers=headers)
        response = connection.getresponse()
        if service and response.status == 200:
            health = json.load(response)
            capabilities = health.get("capabilities") if isinstance(health, dict) else None
            if not isinstance(capabilities, list) or "session_workspaces" not in capabilities:
                name = "Sandbox" if service == "sandbox" else "Filesystem"
                raise ValueError(f"{name} 已连通，但未声明普通聊天工作区支持，请更新 {name} 服务。")
            if service == "filesystem" and "workspace_files" not in capabilities:
                raise ValueError("Filesystem 已连通，但未声明文件管理和分段下载支持，请更新 Filesystem 服务。")
            if service == "sandbox" and "background_jobs" not in capabilities:
                raise ValueError("Sandbox 已连通，但节点未声明后台任务接口，请更新 Sandbox 服务。")
            if service == "sandbox" and "turn_files" not in capabilities:
                raise ValueError("Sandbox 缺少轮次文件接口，请更新 Sandbox 服务并重建运行镜像。")
        return response.status
    finally:
        connection.close()


def local_health(role, config):
    server = config["server"]
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(server["host"], server["host"])
    if role in {"sandbox", "filesystem"}:
        return http_status(host, server["port"], "/health", config[role]["token"], service=role)
    if runtime := config.get("runtime"):
        connection = http.client.HTTPConnection(host, server["port"], timeout=3)
        try:
            connection.request("GET", "/auth/runtime")
            response = connection.getresponse()
            if response.status == 200 and json.load(response).get("mode") != runtime["mode"]:
                raise ValueError("端口上的 Harness 模式与本次配置不一致。")
            return response.status
        finally:
            connection.close()
    return http_status(host, server["port"], "/openapi.json")


def sqlite_status(config: dict) -> bool:
    """只读核对本机配置对应的 SQLite 文件及实例标记，查询状态不会创建主库。"""
    import sqlite3
    from contextlib import closing
    from moegal_factory.profiles import local_database_path

    path = local_database_path(config.get("database", {}).get("path", "")).resolve()
    print("本机 SQLite", path)
    if not path.is_file():
        print("数据库文件不存在，首次启动本机服务时会自动创建")
        return False
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
            if db.execute("SELECT mode FROM moegal_runtime").fetchall() == [("local",)]:
                print("SQLite 归属已确认，日志模式", db.execute("PRAGMA journal_mode").fetchone()[0])
                return True
    except sqlite3.Error:
        pass
    print("无法确认本机数据库，请检查文件路径和访问权限")
    return False


def status(role: str, config: dict, mode: str | None = None) -> int:
    server = config["server"]
    print(f"配置 {config_file(role, mode)}\n服务 {server['host']}:{server['port']}")
    if role == "filesystem":
        print("工作区", config["filesystem"]["workspace_root"])
    good = True
    try:
        code = local_health(role, config)
        print("服务 HTTP", code)
        good = code == 200
    except OSError:
        print("服务未连通")
        good = False
    if role == "harness":
        runtime = config.get("runtime", {})
        if runtime.get("mode") == "local":
            print("运行模式 local")
            print("云端入口", runtime.get("cloud_url") or "未配置")
            return 0 if sqlite_status(config) and good else 1
        db = urlsplit(config["database"]["dsn"])
        print("运行模式", runtime.get("mode", "legacy"), "数据库", db.path.lstrip("/"))
        try:
            with socket.create_connection((db.hostname, db.port or 5432), timeout=3):
                print(f"PostgreSQL {db.hostname}:{db.port or 5432} TCP 已连接")
        except OSError:
            print("PostgreSQL 未连通")
            good = False
        filesystem = config.get("filesystem", {})
        if filesystem.get("token", "") in ("", "CHANGE_ME"):
            print("云端 Filesystem 未配置")
        else:
            fs = urlsplit(filesystem.get("url", "http://127.0.0.1:5001"))
            try:
                code = http_status(fs.hostname, fs.port, fs.path.rstrip("/") + "/health",
                                   filesystem["token"], fs.scheme == "https", service="filesystem")
                print(f"Filesystem {fs.hostname} HTTP {code}")
                good = good and code == 200
            except OSError:
                print("Filesystem 未连通")
                good = False
        if config.get("sandbox", {}).get("enabled"):
            sb = urlsplit(config["sandbox"]["url"])
            try:
                code = http_status(sb.hostname, sb.port, sb.path.rstrip("/") + "/health",
                                   config["sandbox"]["token"], sb.scheme == "https", service="sandbox")
                print(f"Sandbox {sb.hostname} HTTP {code}")
                good = good and code == 200
            except OSError:
                print("Sandbox 未连通")
                good = False
    return 0 if good else 1


def install(
    role: str,
    config: dict,
    python: Path,
    module: str,
    mode: str | None = None,
    api_only: bool = False,
) -> None:
    import pwd

    account = ACCOUNTS[role]
    try:
        user = pwd.getpwnam(account)
    except KeyError:
        run("useradd", "--system", "--user-group", "--no-create-home", "--shell", executable("nologin"), account)
        user = pwd.getpwnam(account)

    path = config_file(role, mode)
    os.chown(path, 0, user.pw_gid)
    path.chmod(0o640)
    writable = ""
    mount_dependency = ""
    if role == "filesystem":
        from filesystem_service.config import Settings
        file_settings = Settings.load()
        workspace = file_settings.workspace_root
        if file_settings.quota_url:
            mount_dependency = f"RequiresMountsFor={unit_path(workspace)}\nConditionPathIsMountPoint={unit_path(workspace)}"
        if workspace.exists() and workspace.stat().st_uid != user.pw_uid and any(workspace.iterdir()):
            raise ValueError("现有非空工作区必须已由 moegal-files 持有，请核对路径与属主")
        workspace.mkdir(parents=True, exist_ok=True)
        os.chown(workspace, user.pw_uid, user.pw_gid)
        workspace.chmod(0o700)
        writable = f'ReadWritePaths="{unit_path(workspace)}"'
    elif config.get("ssh", {}).get("enabled"):
        ssh_dir = LOCAL / "ssh"
        for item, permissions in [(ssh_dir, 0o750), (ssh_dir / "id_ed25519", 0o640), (ssh_dir / "known_hosts", 0o640)]:
            os.chown(item, 0, user.pw_gid)
            item.chmod(permissions)

    # Verify that the installed interpreter and private config are accessible to the service account.
    load = f"Settings.load({mode!r})" if mode else "Settings.load()"
    run("runuser", "-u", account, "--", python, "-c", f"from {module}.config import Settings; {load}")
    options = (f" --mode {mode}" if mode else "") + (" --api-only" if api_only else "")
    name = f"moegal-{role}.service"
    unit = Path("/etc/systemd/system") / name
    content = f"""[Unit]
Description=Moegal {role}
After=network-online.target
Wants=network-online.target
{mount_dependency}

[Service]
User={account}
Group={account}
WorkingDirectory={unit_path(ROOT)}
Environment="HOME={unit_path(PROJECTS[role] / '.local')}"
ExecStart="{unit_path(python)}" -m {module}{options}
Restart=on-failure
RestartSec=3
ProtectHome=true
ProtectSystem=strict
NoNewPrivileges=true
UMask=0077
{writable}

[Install]
WantedBy=multi-user.target
"""
    with tempfile.NamedTemporaryFile(mode="w", dir=unit.parent, delete=False) as stream:
        stream.write(content)
    temporary = Path(stream.name)
    try:
        temporary.chmod(0o644)
        temporary.replace(unit)
    finally:
        temporary.unlink(missing_ok=True)
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", name)
    run("systemctl", "restart", name)
    for _ in range(60):
        try:
            if local_health(role, config) == 200:
                print(f"{name} 已启动")
                return
        except OSError:
            pass
        time.sleep(.5)
    raise ValueError(f"服务未就绪，请运行 journalctl -u {name} -n 50")


def unit_path(path):
    value = str(path)
    if any(c in value for c in '\n\r"\\'):
        raise ValueError(f"systemd 路径包含不支持的字符: {path}")
    return value.replace("%", "%%").replace("$", "$$")


def desktop(args: argparse.Namespace) -> int:
    """检查或构建当前仓库的 Windows 桌面版，由 Rust 管理所有运行时子进程。

    Args:
        args: desktop 命令解析结果，包含开发模式、外部后端和可选的本机配置路径。
    """
    if os.name != "nt":
        raise ValueError("当前桌面开发版只支持 Windows。")
    # Rustup 刚安装时，发起命令的终端可能还未刷新 PATH。
    cargo_home = Path(os.environ.get("CARGO_HOME", Path.home() / ".cargo"))
    if not shutil.which("cargo") and (cargo_home / "bin/cargo.exe").is_file():
        os.environ["PATH"] = str(cargo_home / "bin") + os.pathsep + os.environ.get("PATH", "")
    path = (args.config or config_file("harness", "local")).resolve()
    if args.action == "doctor":
        from moegal_factory.desktop_doctor import check_dependencies, check_ports

        good = check_dependencies()
        print("本机配置", path)
        config = read_config("harness", "local", path=path)
        server = config.setdefault("server", {})
        host, port = server.setdefault("host", "127.0.0.1"), server.setdefault("port", 5000)
        if host not in ("localhost", "127.0.0.1", "::1") or type(port) is not int or not 0 < port <= 65535:
            raise ValueError("请使用回环地址和有效的本机端口。")
        try:
            healthy = local_health("harness", config) == 200
        except (OSError, ValueError, http.client.HTTPException):
            healthy = False
        return 0 if check_ports(config, healthy) and good else 1

    dev = args.action == "dev"
    if not args.external_backend:
        prepare("harness", mode="local", web=False)
    if dev:
        prepare_web()
    else:
        build_web()
    project = WEB / "src-tauri"
    target = project / "target"
    command = [executable("cargo"), "build", "--locked", "--target-dir", target]
    if not dev:
        command.append("--release")
    run(*command, cwd=project)
    binary = target / ("debug" if dev else "release") / "moegal-desktop.exe"
    command = [binary, "--config", path]
    if dev:
        command.append("--dev")
    if args.external_backend:
        command.append("--external-backend")
    print("启动鸽酱", binary, flush=True)
    print("关闭窗口会隐藏到托盘。彻底关闭请从托盘选择「退出鸽酱」。", flush=True)
    child = subprocess.Popen(command, cwd=ROOT)
    try:
        return child.wait()
    except KeyboardInterrupt:
        print("已停止等待。桌面程序的退出和任务确认由系统托盘管理。")
        return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=[*PROJECTS, "desktop"])
    parser.add_argument("action", choices=["init", "start", "install", "status", "doctor", "dev"])
    parser.add_argument("--external-backend", action="store_true", help="桌面端连接已有的本机 Harness")
    parser.add_argument("--config", type=Path, help="指定桌面开发使用的本机 TOML 配置")
    parser.add_argument("--mode", choices=["local", "cloud"], help="选择独立的 Harness 配置")
    parser.add_argument("--api-only", action="store_true", help="跳过前端构建和静态网页托管")
    args = parser.parse_args()
    role, action = args.role, args.action
    if role != "harness" and (args.mode or args.api_only):
        parser.error("--mode 和 --api-only 仅适用于 harness")
    if role == "desktop":
        if action not in {"start", "doctor", "dev"}:
            parser.error("desktop 支持 doctor、dev 和 start")
        if action == "doctor" and args.external_backend:
            parser.error("--external-backend 仅用于 desktop dev 或 desktop start")
        return desktop(args)
    if action in {"doctor", "dev"} or args.external_backend or args.config:
        parser.error("doctor、dev、--external-backend、--config 仅适用于 desktop")
    if args.api_only and action not in {"start", "install"}:
        parser.error("--api-only 仅用于启动或安装")
    if action == "init":
        initialize(role, args.mode)
        return 0
    config = read_config(role, args.mode)
    runtime = config.get("runtime", {}) if role == "harness" else {}
    # 自动选中的配置也要传给子进程，避免同时存在两套配置时启动另一实例。
    mode = args.mode
    if role == "harness" and not mode and config_file(role).name != "harness.toml":
        mode = runtime["mode"]
    if args.api_only and not runtime:
        parser.error("--api-only 需要含 runtime.mode 的独立配置")
    if action == "status":
        return status(role, config, args.mode)
    if action == "install" and (sys.platform != "linux" or os.getuid() != 0):
        raise ValueError("install 需要在 Linux systemd 主机上以 root 运行")
    python = prepare(role, system_service=action == "install", mode=runtime.get("mode"),
                     web=runtime.get("web", True) and not args.api_only)
    module = "moegal_factory" if role == "harness" else role + "_service"
    if role == "sandbox" and action == "install":
        from sandbox_service.install import install as install_sandbox
        install_sandbox(python)
        for _ in range(90):
            try:
                if local_health(role, config) == 200:
                    return 0
            except OSError:
                pass
            time.sleep(.5)
        raise ValueError("Sandbox 未就绪，运行 journalctl -u moegal-sandbox -n 50")
    if action == "install":
        install(role, config, python, module, mode, args.api_only)
        return 0
    os.chdir(ROOT)
    command = [str(python), "-m", module]
    if mode:
        command.extend(["--mode", mode])
    if args.api_only:
        command.append("--api-only")
    if os.name != "nt":
        os.execv(python, command)
    child = subprocess.Popen(command)
    try:
        return child.wait()
    except KeyboardInterrupt:
        return child.wait(timeout=20)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, KeyError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
