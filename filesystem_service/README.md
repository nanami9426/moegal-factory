# Filesystem 文件服务

Filesystem 用 FastAPI 提供工作区接口，使用服务器磁盘存储文件。部署后日常维护两处：Git 克隆中的 `filesystem_service/`（代码、配置和虚拟环境），以及专用账号独占的外部工作区。这个角色可以单独部署，不依赖 PostgreSQL、模型密钥或沙箱。

## 从新机部署

以下命令在 Linux systemd 服务器上运行，预先安装 Git、Python 3.11+ 与 uv，确保 root 的 PATH 能找到 uv。将仓库放在服务账号可遍历的系统路径，当前 ECS 使用 `/opt/moegal_factory`。

```sh
sudo git clone https://github.com/nanami9426/moegal-factory.git /opt/moegal_factory
cd /opt/moegal_factory/filesystem_service
sudo python3 ../deploy.py filesystem init
sudoedit filesystem.toml
sudo python3 ../deploy.py filesystem install
sudo python3 ../deploy.py filesystem status
```

首次初始化生成随机令牌，再次初始化保留原配置。将令牌填入 Harness 的 `[filesystem].token`。安装器在本目录安装锁定依赖，创建 `moegal-files` 专用账号和工作区，按 TOML 生成 systemd 注册并启用开机启动。代码与配置由管理员管理，服务账号只读配置，工作区权限为 `0700`。默认只监听回环地址，远程 Harness 可使用 [项目自带的 SSH 隧道](../README.md#连接仅监听本机的-ecs-服务)。

## 配置在哪里，有什么用

真实配置为本目录的 `filesystem.toml`，字段示例见 [filesystem.example.toml](filesystem.example.toml)。工作区位于仓库之外，更新 Git 代码时保留。

| 配置项 | 用途 |
|---|---|
| `server.host`、`server.port` | Uvicorn 的监听地址，默认 `127.0.0.1:5001`。 |
| `filesystem.token` | 所有工作区 API 和 `/health` 的 Bearer 令牌，需与 Harness 一致。 |
| `filesystem.workspace_root` | 已挂载的外部存储或本地磁盘上的绝对目录。默认 `/srv/moegal/workspaces`，安装器也用它设置 systemd 的可写目录。 |

文件存储在 `<workspace_root>/<用户 UUID>/<项目 UUID>/`，删除标记存于同一根目录的 `.removed/`。保持一个服务进程，以便项目锁和版本校验覆盖全部写入。已有非空工作区应由 `moegal-files` 持有。迁移路径时先停写，完整复制文件（含隐藏标记），核对内容和所有权后编辑 TOML，重新运行 `install`。

## 验证与维护

在本目录运行以下命令，可在临时测试工作区验证鉴权、创建、写入和读取。它使用随机 UUID，最后删除本次测试工作区，保留服务的删除标记。

```sh
sudo .venv/bin/python - <<'PY'
import tomllib
from uuid import uuid4
import json
from urllib.request import Request, urlopen
from urllib.parse import quote

with open("filesystem.toml", "rb") as f:
    config = tomllib.load(f)
server = config["server"]
host = {"0.0.0.0": "127.0.0.1", "::": "[::1]"}.get(server["host"], server["host"])
base = f"http://{host}:{server['port']}/workspaces/{uuid4()}/{uuid4()}"
headers = {"Authorization": "Bearer " + config["filesystem"]["token"], "Content-Type": "application/json"}
def request(method, path="", body=None):
    data = json.dumps(body).encode() if body is not None else None
    with urlopen(Request(base + path, data=data, headers=headers, method=method), timeout=5) as response:
        return response.read()
request("PUT")
try:
    request("PUT", "/file", {"path": "check.txt", "content": "ok", "expected_version": None})
    assert json.loads(request("GET", "/file?path=" + quote("check.txt")))["content"] == "ok"
    print("读写成功")
finally:
    request("DELETE")
PY
```

- 状态和日志：`sudo python3 ../deploy.py filesystem status`、`journalctl -u moegal-filesystem -n 50`。令牌错误返回 401。
- 重启：`sudo systemctl restart moegal-filesystem`。修改工作区路径或升级代码后，执行 `git pull --ff-only`（仅升级时）及 `sudo python3 ../deploy.py filesystem install`。
- 前台调试：在独立测试克隆中运行 `python3 ../deploy.py filesystem start`，使用该克隆自己的 TOML、端口和工作区。运行账号需要对测试目录有读写权限。
- 备份：保存私有 TOML 和整个外部工作区。完整恢复应用时，配套恢复 Harness 使用的 PostgreSQL 数据库，保持用户和项目 UUID 对应。

## 与沙箱共享工作区

启用项目沙箱时，在同一 Linux 主机准备带项目配额的 XFS 卷，并运行 `sudo python3 -m sandbox_service.host link-filesystem`。它在本目录的 `filesystem.toml` 中登记沙箱配额接口及专用令牌。文件操作与沙箱使用同一个独占租约，沙箱释放后，文件面板可读取命令写入的内容。部署步骤和存量工作区切换见 [Sandbox README](../sandbox_service/README.md)。
