# 部署与开发验证

[项目 Wiki](../README.md)

第一次部署先准备 PostgreSQL 和 Filesystem，再启动 Harness。需要让 Agent 执行命令时再接入 Sandbox。Windows 或 Linux 都可运行 Harness，Linux 常驻服务使用 systemd。

## 本地启动

需要 Git、Python 3.11+、uv、Node.js 22.12+ 和 npm。使用 SSH 转发时还需要 OpenSSH 客户端。部署工具按锁文件安装依赖，优先复用启动脚本的 Python 3.11–3.14，其他版本使用 uv 提供的 3.14。单独安装 Filesystem 需要 Git、Python 3.11+ 和 uv。[部署脚本](../../deploy.py) · [Filesystem 部署](../../filesystem_service/README.md)

```sh
git clone https://github.com/nanami9426/moegal-factory.git
cd moegal-factory
python deploy.py harness init
```

1. 编辑根目录生成的 `harness.toml`。填写已创建的 UTF-8 PostgreSQL 15+ 数据库连接串、Filesystem 的 URL 和服务令牌，以及用于聊天的 DeepSeek 密钥。数据库账号需要能在目标库创建表。远程服务只监听回环地址时，先配置下文的 [SSH 转发](#ssh-转发)。
2. 在根目录运行 `python deploy.py harness start`。首次启动会安装依赖并构建前端。打开[默认网页](http://127.0.0.1:5000/) 或 [FastAPI 接口文档](http://127.0.0.1:5000/docs)。Linux 可将命令里的 `python` 换成 `python3`。
3. 在另一个终端运行 `python deploy.py harness status`。它检查后端 HTTP、PostgreSQL TCP 端口、Filesystem 鉴权以及已启用的 Sandbox。要验证完整读写链路，登录后打开项目，写入并预览一个项目文件。前台进程按 Ctrl+C 会连同它启动的 SSH 隧道一起关闭。

## 配置位置

`init` 按模板创建本机配置，重复执行会保留已有文件。配置和私钥位于当前克隆，Git 跟踪示例模板。各服务独立管理配置与虚拟环境。[Harness 配置模板](../../harness.example.toml)

| 位置 | 要填写的内容 |
| --- | --- |
| `harness.toml` 的 `[server]` | 网页与 API 的监听主机和端口、对外站点来源 `public_origin`、HTTPS Cookie 开关 `secure_cookie`。 |
| `[database]` | `dsn` 连接正式库，`test_dsn` 用于独立测试库。连接串中的密码按 URL 规则编码。 |
| `[filesystem]` | `url` 为 Harness 可达的网关地址，`token` 与文件服务的服务端令牌一致。 |
| `[model]`、`[sandbox]` | `model.api_key` 用于 DeepSeek 聊天和模型目录。`sandbox.enabled` 开启命令工具，`url` 和 `token` 指向内部沙箱协调器。 |
| `[ssh]`、`.local/ssh/` | SSH 主机、账号、各服务的远端端口、转发私钥和可信主机公钥。 |
| `filesystem_service/filesystem.toml` | 文件网关的监听地址、令牌和外部工作区绝对路径。[部署与验收](../../filesystem_service/README.md) |
| `sandbox_service/sandbox.toml` | OpenSandbox 协调器、认证、镜像、运行账号、项目卷和配额。[安装与运维](../../sandbox_service/README.md) |

## SSH 转发

Harness 运行在 ECS 宿主机或能通过私网直连服务时，可设置 `ssh.enabled = false` 并填写直接可达的地址。从开发机访问仅监听远端回环地址的服务时，可使用以下转发配置。

| 字段 | 示例 |
| --- | --- |
| `database.dsn` 的主机和端口 | `127.0.0.1:15432` |
| `filesystem.url` | `http://127.0.0.1:15001` |
| `sandbox.url` 与 `ssh.sandbox_port`（启用命令工具时） | `http://127.0.0.1:15002`、`5002` |
| `ssh.enabled`、`ssh.host`、`ssh.user` | `true`、ECS 主机名或 IP、`moegal-forward` |
| `ssh.port`、`ssh.database_port`、`ssh.filesystem_port` | `22`、`5432`、`5001` |

首次接入时，在仓库根目录运行 `ssh-keygen -t ed25519 -f .local/ssh/id_ed25519`。`harness init` 会创建该目录。无人值守服务使用专用密钥，私钥仅供运行账号读取。由 ECS 管理员将公钥加入专用转发账号的 `authorized_keys`，限制到所启用服务的目的端口。三个服务都启用时，公钥行前缀可用 `restrict,port-forwarding,permitopen="127.0.0.1:5432",permitopen="127.0.0.1:5001",permitopen="127.0.0.1:5002"`。管理员还应将账号限制为仅可本地转发并禁用交互会话。

从已信任的管理连接取得主机公钥（例如 `/etc/ssh/ssh_host_ed25519_key.pub`）。在 `.local/ssh/known_hosts` 写入 `主机名 ssh-ed25519 公钥内容`，非默认 SSH 端口使用 `[主机名]:端口`。Harness 启动时建立隧道，断线后重连。端口被占用、主机指纹或认证失败时，查看启动错误。[隧道实现](../../moegal_factory/tunnel.py)

## Linux 常驻部署

把仓库放在运行账号可以遍历的位置，例如 `/opt/moegal_factory`。用管理员账号初始化并填写 `harness.toml` 后执行以下命令。

```sh
sudo python3 deploy.py harness install
sudo python3 deploy.py harness status
journalctl -u moegal-harness -n 50
```

安装器创建 `moegal-harness` 运行账号、构建网页、安装并启用 systemd 单元。网页和 API 共用 `server.port`。提供 HTTPS 时，反向代理应把站点流量（含 SSE 流）转给该端口，`server.public_origin` 填浏览器访问的完整来源（协议、主机及可选端口，末尾无斜杠），并启用 `server.secure_cookie`。修改配置后执行 `sudo systemctl restart moegal-harness`。更新代码可执行 `git pull --ff-only` 后重新运行 `install`。

## 开发验证

在 `harness.toml` 的 `database.test_dsn` 填写一个**独立于正式库**的测试数据库，测试账号需要建 schema 权限。后端测试和连接真实后端的浏览器用例会在该数据库创建并清理各自的 schema。依赖 SSH 时先保持 Harness 运行，以提供转发端口。[测试服务夹具](../../tests/services.py) · [浏览器后端夹具](../../frontend/tests/streaming_backend.py)

在仓库根目录执行下列检查。前端依赖由首次启动安装，也可先执行 `npm --prefix frontend ci`。首次运行浏览器用例时，如本机缺少 Playwright 的 Chromium，在 `frontend/` 内执行 `npx playwright install chromium`。

```sh
uv run --locked python -m unittest discover -s tests
npm --prefix frontend run build
npm --prefix frontend run test:e2e
```

要复现单一行为，可在各个[功能专题](../README.md)末尾找到对应测试。[后端用例](../../tests/) · [浏览器用例](../../frontend/tests/) · [前端命令](../../frontend/package.json)
