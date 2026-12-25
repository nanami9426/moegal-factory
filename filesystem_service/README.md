# Filesystem 文件服务

Filesystem 用 FastAPI 提供工作区接口，使用服务器磁盘存储文件。部署后日常维护两处：Git 克隆中的 `filesystem_service/`（代码、配置和虚拟环境），以及专用账号独占的外部工作区。这个角色可以单独部署，不依赖 PostgreSQL、模型密钥或沙箱。

图片原件保存在上传目录，暂存过程中由 Pillow 校验真实格式并报告尺寸。工作区内的图片读取受沙箱租约限制。升级图片功能时同时更新 Harness 和 Filesystem，并重新执行 `deploy.py filesystem install` 安装锁定的 Pillow 依赖。[附件接口与验证](../docs/backend/filesystem/uploads.md)

## 项目和普通聊天

文件网关提供两组[内部接口](app.py)。Harness 先核对账号和工作区归属，再使用网关凭证访问。两组接口都能列目录、读取文件信息、下载二进制内容、上传文件、按版本读写文本和管理目录。

| 归属 | 网关路径 | 云端卷内的工作目录 | 本机工作目录 |
| --- | --- | --- | --- |
| 项目 | `/workspaces/{账号}/{项目}` | `<账号>/<项目>/` | `projects/<账号>/<项目>/` |
| 普通聊天 | `/sessions/{账号}/{会话}` | `.sessions/<账号>/<会话>/` | `sessions/<账号>/<会话>/` |

项目目录由同项目聊天共享。普通聊天的文件只在该会话和当前环境中使用。首次查看尚未使用的普通聊天时，根目录返回空列表。首次写入或执行命令时创建目录，后续轮次和服务重启后都能读到文件。删除普通聊天会回收该会话的工作目录和上传原件，删除单段项目聊天会保留项目。

[文件权限](files.py)按根目录下的保留名称判断。普通聊天通过附件接口读取 `user_upload/`，通用目录和文件接口不提供上传原件和 `memory/`。项目仍可读取上传区文本，文件工具不能写入原件。只有项目提供[记忆](../docs/backend/agent/memory.md)的读写和删除，删除仅限 `memory/` 下的单个文本文件，且要核对版本。

可在仓库根目录运行 `uv run --locked python -m unittest tests.test_session_filesystem`，用临时目录验证重启后读取、同名项目与会话隔离、原件保护、记忆权限和删除重试。[验证用例](../tests/test_session_filesystem.py)

## 文件管理与大文件传输

[文件操作](operations.py)和[下载](binary.py)都使用工作区相对路径。每个接口前加上表中对应的网关路径。创建普通聊天的首个目录或文件前，Harness 会先用 `PUT` 确保该工作区已创建并设置配额。

| 网关请求 | 行为 |
| --- | --- |
| `GET /files?details=true`、`GET /file-info?path=head.glb` | 返回文件大小、修改时间、媒体类型、权限和管理版本。原件从附件接口列出。 |
| `HEAD /download?path=head.glb`、`GET /download?path=head.glb` | 支持单段 `Range` 和 `If-Range`。同一份文件的路径查询和下载使用相同的版本标识。原件的 `/uploads/{归属}/{账号}/{编号}/file` 接口同样支持分段传输。 |
| `POST /files?path=head.glb&size=4` | 以原始字节为请求体。上传到普通目录，校验长度后才发布。云端单文件上限 32 MiB，本机不限。 |
| `POST /file-operations` | 新建目录、改名、移动、复制和删除。目标不能覆盖已有路径。复制原件前由 Harness 校验附件 ID。 |

使用代理时应保留 `Range`、`If-Range`、`Content-Range`、`Content-Length` 和 `ETag`。完整下载按 64 KiB 分块传输。预览模式单次最多传输 32 MiB，分段读取只计算该段长度。文件操作与普通文件上传会等待进程内写锁，若卷有前台或后台挂载则返回 409。工作目录使用 XFS 配额，空间不足时操作失败，不发布未完成的目标。

可运行 `uv run --locked python -m unittest tests.test_workspace_binary tests.test_workspace_operations`，覆盖断开下载、版本变化、复制失败、非空目录、保留路径和挂载冲突。见[下载测试](../tests/test_workspace_binary.py)和[操作测试](../tests/test_workspace_operations.py)。

## 本机 Windows 工作区

选择本机时，Harness 通过[进程内客户端](../moegal_factory/workspaces/local.py)调用[文件接口](app.py)，无需为本机项目启动额外的文件服务。云端项目继续使用下文的独立网关。两处存储互不迁移。

[本机存储](local.py)使用 Harness 的 `native.workspace_root`，默认是仓库内的 `.local/windows/`。原件先暂存在 `.uploads/draft/<账号>/`，消息接纳后移动到项目或普通聊天的 `user_upload/`。同一目录也供[本机 PowerShell](../moegal_factory/jobs/windows.py)和[本机 MCP 服务](../docs/backend/agent/mcp.md)使用。文件工具禁止覆盖原件，本机命令没有沙箱隔离。处理模型时请把结果写到工作目录中的其他位置。

本机原件按流写入磁盘，不设单文件和上传区容量上限，需有足够磁盘空间。超过 32 MiB 或像素超出视觉处理上限的本机图片保留为普通附件，不能直接用于视觉输入。云端网关保留 32 MiB 单文件限制。

本机下载时，Harness 在核对账号与文件归属后打开文件，直接按 64 KiB 分块读取。下载结束或提前关闭时释放文件句柄。[下载实现](../moegal_factory/workspaces/local.py)

在仓库根目录运行 `uv run --locked python -m unittest tests.test_local_filesystem`，可用临时目录验证大文件上传下载、中断清理、读取、重试和删除，不依赖远端服务。

## 从新机部署

以下命令在 Linux systemd 服务器上运行，预先安装 Git、Python 3.11+ 与 uv，确保 root 的 PATH 能找到 uv。将仓库放在服务账号可遍历的系统路径，例如 `/opt/moegal_factory`。

```sh
sudo git clone https://github.com/nanami9426/moegal-factory.git /opt/moegal_factory
cd /opt/moegal_factory/filesystem_service
sudo python3 ../deploy.py filesystem init
sudoedit filesystem.toml
sudo python3 ../deploy.py filesystem install
sudo python3 ../deploy.py filesystem status
```

首次初始化生成随机令牌，再次初始化保留原配置。将令牌填入 Harness 的 `[filesystem].token`。安装器在本目录安装锁定依赖，创建 `moegal-files` 专用账号和工作区，按 TOML 生成 systemd 注册并启用开机启动。代码与配置由管理员管理，服务账号只读配置，工作区权限为 `0700`。默认只监听回环地址，远程 Harness 可使用 [项目自带的 SSH 隧道](../docs/operations/deployment.md#ssh-转发)。

## 配置在哪里，有什么用

真实配置为本目录的 `filesystem.toml`，字段示例见 [filesystem.example.toml](filesystem.example.toml)。工作区位于仓库之外，更新 Git 代码时保留。

| 配置项 | 用途 |
|---|---|
| `server.host`、`server.port` | Uvicorn 的监听地址，默认 `127.0.0.1:5001`。 |
| `filesystem.token` | 所有工作区 API 和 `/health` 的 Bearer 令牌，需与 Harness 一致。 |
| `filesystem.workspace_root` | 已挂载的外部存储或本地磁盘上的绝对目录。默认 `/srv/moegal/workspaces`，安装器也用它设置 systemd 的可写目录。 |

项目和普通聊天的删除标记分别存于卷根目录的 `.removed/` 和 `.sessions/.removed/`，防止迟到的写入重新创建工作区。保持一个服务进程，以便工作区锁和版本校验覆盖全部写入。已有非空工作区应由 `moegal-files` 持有。迁移路径时先停写，完整复制文件（含隐藏目录和标记），核对内容和所有权后编辑 TOML，重新运行 `install`。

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

## 上传原件与升级

在外部工作区卷内，`.uploads/draft/<账号>/` 存放暂存字节，`.uploads/project/<账号>/<项目>/user_upload/` 和 `.uploads/session/<账号>/<会话>/user_upload/` 存放原件。项目目录中可访问的 `user_upload/` 对应这个独立位置。备份要包含隐藏目录和同一时间点的 PostgreSQL 索引。

若草稿上传成功，但普通聊天发送时报 500，可查看 `journalctl -u moegal-filesystem`。旧版沙箱验收脚本可能以 root 创建 `.uploads/session/`，日志会在 `/uploads/session/.../reservation` 报 `Permission denied`。在工作区卷内用 `stat -c '%U %G %a' .uploads/session` 核对。若这个目录归 root，执行 `sudo chown moegal-files:moegal-files .uploads/session` 和 `sudo chmod 700 .uploads/session` 修正目录本身，然后在聊天里重试。当前[验收脚本](../sandbox_service/smoke.py)通过文件网关发布测试原件，使用与聊天相同的服务账号。

升级时先停止接收新请求并等待前后台任务退出，一起更新 Filesystem、Sandbox 和 Harness。Filesystem 启动时在项目独占租约内将旧的同名文件或目录移至 `user_upload.legacy`，如有重名则追加编号。先启动新 Sandbox 和 Filesystem，再开放 Harness。反向代理应允许至少 32 MiB 的原始请求体。可在普通聊天上传并下载二进制文件，核对两个文件的 SHA-256，然后删除聊天检查原件目录回收。[上传与绑定示例](../docs/backend/filesystem/uploads.md#上传与绑定示例)

## 与沙箱共享工作区

启用沙箱时，在同一 Linux 主机准备带项目配额的 XFS 卷，并运行 `sudo python3 -m sandbox_service.host link-filesystem`。它在本目录的 `filesystem.toml` 中登记沙箱配额接口及专用令牌。项目使用 `/quota`，普通聊天使用 `/session-quota`。每个项目和每个普通聊天的工作目录都有独立的 XFS 配额。普通聊天上传原件仍由 Harness 单独计算容量。

项目和普通聊天的[租约](locking.py)分别保存在卷根目录的 `.leases/` 和 `.sessions/.leases/`。前台命令占用期间，网页和其他轮次通过网关访问工作区可能返回 409。同轮 Agent 的文件工具在[已有容器内操作](../sandbox_service/README.md#同一轮里交替执行命令和文件工具)。网关和容器共用[文件版本与文本写入](disk.py)以及[目录操作](disk_operations.py)，改动这些模块后也要重建沙箱镜像。后台命令与文件面板可同时读取工作区。删除时需等待使用该目录的沙箱回收。[Sandbox 部署和迁移说明](../sandbox_service/README.md)

升级时按[上传原件与升级](#上传原件与升级)的顺序更新三个服务。Sandbox 和 Filesystem 的鉴权 `GET /health` 应在 `capabilities` 中包含 `session_workspaces`。Filesystem 还需包含 `workspace_files`，运行 `python3 deploy.py filesystem status` 可检查当前版本是否支持文件管理。验证时在普通聊天执行 `printf 'ok' > check.txt`，下一轮执行 `cat check.txt`，应看到 `ok`。其他聊天不应出现这个文件。以前已随临时沙箱回收的文件无法恢复。
