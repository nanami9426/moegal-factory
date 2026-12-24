# OpenSandbox 执行服务

用户登录 Harness 后在聊天框提交任务。模型需要执行命令时调用 `run_command(command)`。Harness 根据已鉴权的会话确定用户和项目，只把命令交给 Sandbox。普通问答可以全程不创建实例。

| 聊天位置 | 沙箱内的 /workspace | 回复结束后 |
|---|---|---|
| 普通会话 | 读写挂载账号和会话独享的目录 | 回收容器，文件保留到删除该聊天 |
| 项目会话 | 读写挂载 Filesystem 上该用户的项目目录 | 回收容器，项目文件保留，包括删除和失败命令已写入的内容 |

前台工具 `run_command` 每轮复用一个沙箱。节点默认允许两个前台沙箱并行，可在 `[sandbox]` 设置正整数 `foreground_slots`，重启 Sandbox 生效。不同普通聊天和不同项目可同时执行。同一工作区每次只允许一个前台沙箱占用，释放前网页文件面板可能提示工作区正在使用。

当前台名额已满或工作区被占用时，节点返回带 `Retry-After` 的 HTTP 409。Harness 在最多 5 分钟内用原命令编号再次申请。命令登记后的冲突或网络中断不会触发自动重发。前台沙箱从首次获得名额起每轮最多 5 分钟、16 条命令，每条最多 60 秒，每个账号每小时最多 60 条。每条命令从 `/workspace` 启动 Bash，内置 Python 3.11 和 curl。stdout、stderr 各保留前 8 KiB。

## 同一轮里交替执行命令和文件工具

例如，Agent 用 `run_command` 建立目录后调用 `write_file` 保存项目记忆。[协调器](app.py)通过内部 `POST /turns/{owner}/{turn}/files` 核对账号、项目、会话、有效期和独占标记，随后在当前容器内调用[文件程序](turn_files.py)。文件操作与命令串行，不消耗命令次数。目录管理还要求没有后台任务挂载。容器回收后，后续请求不能再使用旧轮次。

[安装器](install.py)离线构建镜像时，仅向 Docker 提交 Dockerfile、容器文件程序及两个共享模块 [disk.py](../filesystem_service/disk.py) 和 [disk_operations.py](../filesystem_service/disk_operations.py)。更新这些文件时，在任务排空后运行 `sudo python3 deploy.py sandbox install` 重建镜像并更新协调器。运行 `python3 deploy.py sandbox status` 核对 `turn_files` 能力及镜像标签，再用 `sudo sandbox_service/.venv/bin/python -m sandbox_service.smoke` 验证同轮写入、外部访问冲突和跨轮读取。

Agent 的 `read_image` 可通过内部 `GET /turns/{owner}/{turn}/image?path=render.png` 观察正在使用的前台沙箱中的图片。路径限于 `/workspace` 内的普通文件，不跟随链接，不通过文本命令输出传输图片；原件上限 32 MiB。调用不新建容器，节点核对轮次归属、有效期、容器身份和挂载后才读取。升级视觉工具需同步更新 Sandbox、Harness 和 Filesystem。[视觉 Agent 工具](../docs/backend/agent/README.md#本轮有哪些工具)

耗时命令使用 `submit_command(command, description)`。每个任务有独立容器，网络模式与前台命令一致。前后台容器读写同一工作目录，可通过文件交接结果。同时处理多个任务时应选用不同输出路径，避免相互覆盖。节点默认允许 10 个后台任务并行，超出后按提交顺序排队。可在 `[sandbox]` 设置 `background_slots` 和 `background_seconds`，后者默认 3600 秒，从命令开始执行算起。

有空位时工具返回任务编号和“已提交”。排队时先返回“正在排队”，获得空位时再向原会话发送一次“已提交”。`list_tasks()` 可查看本会话执行中、排队中的任务及最近输出。展开聊天中的任务行可读日志、查看退出码或取消任务。Harness 把结果送进下一次模型请求，会话空闲时会自动续答，浏览器可以关闭。

节点将队列和每个任务最近的 128 个日志块写入 SQLite。Harness 将提交记录和待送达事件存入 PostgreSQL，与会话历史一起确认送达。Harness 重启后会继续检查同一个任务编号。沙箱服务重启后会回收执行中的容器、报告中断并继续调度排队任务。

## 普通聊天工作区

[工作区定位](workspace.py)按账号和会话编号选择 `.sessions/<账号 ID>/<会话 ID>/`。项目聊天优先使用项目目录。首次执行命令可直接建立普通聊天目录，后续轮次、[后台任务](jobs.py)和文件面板都能读取。普通聊天的上传原件保留在 `.uploads/session/<账号 ID>/<会话 ID>/user_upload/`，即使目录为空也单独只读挂载。仅缺少项目和会话编号的旧版内部命令请求沿用临时目录。

只有 `/workspace` 中的文件随会话保留。容器内的临时软件安装、进程和 `/tmp` 仍随容器回收。失败或取消前已经写入的文件也可能保留。要验证持久化，在云端普通聊天执行 `echo example > first.txt`，下一轮执行 `cat first.txt`。新开普通聊天执行 `test ! -e first.txt` 应返回 0。

[协调器](app.py)与文件网关通过 `.sessions/.leases/` 同步操作。前台轮次持有 `.busy`，后台任务各持一个 `.job.*`，两者可以并行。删除聊天等全部挂载释放后再清理目录。网关的删除标记保存在 `.sessions/.removed/`，防止迟到的命令重新创建该目录。升级时排空任务，同步更新 Sandbox、Filesystem 和 Harness，先启动 Sandbox 再启动 Filesystem。此前已经回收的临时文件无法恢复。

## 为什么取消后工作区仍在使用

容器启动期间取消命令时，节点可能还没收到容器编号。为避免迟到的容器继续访问已删除的目录，节点会暂时保留名额和挂载标记。前台在未发现容器时等到本轮获准启动后 355 秒，后台等到任务获准启动后 `background_seconds + 180` 秒，默认 63 分钟。到期后节点再次确认容器已回收，再释放标记。期间删除工作区可能返回 409，Harness 会重试清理。

[协调器](app.py)先把轮次或任务编号写入同目录的 `.pending`，落盘后再原子改名为挂载标记。中断遗留的 `.pending` 不阻止访问。启动时发现旧版遗留的空 `.busy`，节点会在该工作区没有待回收轮次后清理。可在仓库根目录执行 `python -m unittest tests.test_session_sandbox` 验证中断、重启和取消时的行为。

## 新机部署

执行节点使用 Linux、systemd、Docker Engine、gVisor 和开启项目配额的 XFS。启用项目沙箱时，Sandbox 与 Filesystem 必须同机部署并共享项目卷，以保证独占租约和硬配额生效。Harness 可以直连或通过 SSH 转发访问执行节点。

1. 克隆仓库，在根目录工作。安装 Git、Python 3.11+、uv、Docker Engine、xfsprogs、util-linux 及 bzip2。先按 [Filesystem 部署说明](../filesystem_service/README.md) 初始化独立的 `moegal-files` 账号与工作区。项目工具可从 [gVisor 官方发布源](https://gvisor.dev/docs/user_guide/install/) 安装运行时并校验 SHA-512。镜像使用带 curl 和 CA 证书的 `python:3.11-bookworm` 和 `opensandbox/execd:v1.1.0`。
2. 在新执行节点上准备存储。以下命令为新建的 Docker 数据和项目卷分别预留 6 GiB、4 GiB，并登记到 fstab。先准备卷再启动 Docker，避免初始化产生的数据占用挂载目录。Docker 须使用传统 `overlay2`，写层配额依赖 XFS。确认主机有足够空间。可在命令末尾添加 `--size-gib 32` 为**新卷**预留 32 GiB；此选项不扩容已有卷。已有 Docker 数据或工作区请先按下节迁移。

   ```sh
   sudo python3 -m sandbox_service.host volume docker /var/lib/docker
   sudo python3 -m sandbox_service.host volume projects /srv/moegal/workspaces
   sudo chown moegal-files:moegal-files /srv/moegal/workspaces
   sudo chmod 700 /srv/moegal/workspaces
   ```

3. 配置 Docker 并准备镜像。`host runtime` 安装缺少的 gVisor 二进制，合并 `/etc/docker/daemon.json` 中的运行时、写层和日志限额设置，登记 Docker 的 systemd 数据卷依赖并启动服务。新节点默认使用 systrap，再次运行保留已选平台。现有 Docker 节点需要在维护窗口排空容器。

   ```sh
   sudo python3 -m sandbox_service.host runtime
   sudo docker pull python:3.11-bookworm
   sudo docker pull opensandbox/execd:v1.1.0
   ```

   离线主机可以用其他机器从同一来源拉取对应 Linux 架构的镜像，再通过 `docker save`、SSH、`docker load` 导入。

4. 运行下列命令。编辑生成的 `sandbox_service/sandbox.toml`，保证 `workspace_root` 与 Filesystem 配置一致。首次安装会根据 `moegal-files` 的 UID/GID 构建运行镜像。协调器持有 Docker 管理和 XFS 配额权限，因此由 systemd 以 root 启动，控制接口仅监听回环地址。用户命令在 gVisor 容器内以 `moegal-files` 对应的非 root UID 执行。

   ```sh
   sudo python3 deploy.py sandbox init
   sudo python3 -m sandbox_service.host link-filesystem
   sudo python3 deploy.py sandbox install
   sudo python3 deploy.py filesystem install
   sudo python3 deploy.py sandbox status
   sudo sandbox_service/.venv/bin/python -m sandbox_service.smoke
   ```

5. 填写 Harness 的 `[sandbox]`，设 `enabled = true`，把 `token` 设为 Sandbox 私有配置里的令牌。两者同机时 `url = "http://127.0.0.1:5002"`；通过 SSH 时可使用 `url = "http://127.0.0.1:15002"`、`ssh.sandbox_port = 5002`，并在已有专用转发公钥上增加 `permitopen="127.0.0.1:5002"`。重启 Harness。前端仍只访问 Harness 网页端口。

## 排查 WSL 沙箱启动失败

如果第一条命令就失败，先查 `sudo journalctl -u moegal-sandbox -n 100`。遇到 `SANDBOX_EXECD_START_FAILED` 和 `creating process: out of memory` 时，先用空命令单独验证 gVisor，再检查内核是否有内存耗尽记录。

```sh
sudo docker run --rm --network=none --runtime=runsc --entrypoint /bin/true moegal-sandbox:python311
sudo journalctl -k -b | grep -Ei 'out of memory|oom-kill'
```

若最小容器也无法启动，且 runsc 调试日志显示 `failed to install seccomp notify rules: device or resource busy`，可在支持 KVM 的节点切换 gVisor 平台。先更新节点代码，确认 `/dev/kvm` 可用，等任务和容器全部退出。修改运行时会重启 Docker，需安排维护窗口。

```sh
test -c /dev/kvm
sudo systemctl stop moegal-sandbox
sudo python3 -m sandbox_service.host runtime --platform kvm
sudo docker run --rm --network=none --runtime=runsc --entrypoint /bin/true moegal-sandbox:python311
sudo systemctl start moegal-sandbox
sudo python3 deploy.py sandbox status
```

用普通聊天执行 `pwd`，应返回 `/workspace`。恢复默认平台时用 `--platform systrap` 重复上述步骤。[配置工具](host.py)和[启动检查](runtime.py)只接受明确的 systrap 或 KVM，两者都通过 gVisor 隔离命令。

## 文件和配置

| 位置 | 管理内容 |
|---|---|
| `sandbox_service/sandbox.toml` | 协调器的回环地址、服务令牌、私有控制面端口、运行镜像、Filesystem 账号、宿主项目卷的位置。模板见 [sandbox.example.toml](sandbox.example.toml)。 |
| `sandbox_service/.local/` | 自动生成的 OpenSandbox 控制面配置、元数据和轮次/命令登记库。随项目私有配置一同备份。 |
| `filesystem_service/filesystem.toml` | 文件根目录和服务令牌。`link-filesystem` 填入仅能设置配额的内部凭证及地址。 |
| 外部 XFS 工作区 | 项目目录、普通会话目录、原件、删除标记、租约和配额编号数据库。每个工作区默认最多 256 MiB、16384 个 inode。备份整个卷，包含隐藏目录。 |
| `/var/lib/moegal-sandbox/*.xfs` | 使用项目工具新建的固定大小卷镜像。Docker 镜像/可写层与用户工作区分卷。 |

### 调整节点资源

在 `sandbox.toml` 的现有 `[sandbox]` 段中，可按主机容量配置以下正整数。省略字段时保留表中的默认值。修改配置后等待当前任务结束，重启协调器。项目原件与项目文件共用项目硬配额。普通聊天各有独立的工作目录硬配额，原件仍受 Harness 单独管理的[上传限额](../docs/backend/filesystem/uploads.md#上传大小和可用空间)约束。文件网关通过受限令牌调用 `PUT /session-quota/{owner}/{session}` 为已创建的聊天目录分配配额。

| 配置项 | 默认值 | 用途 |
| --- | ---: | --- |
| `cpu_millis` | 500 | 单容器 CPU 额度（1000 为 1 核）。 |
| `memory_mib` | 512 | 单容器内存，单位 MiB。 |
| `disk_mib` | 128 | 单容器可写层硬配额，单位 MiB。 |
| `project_mib` | 256 | 每个项目或普通聊天工作目录的 XFS 硬配额，单位 MiB。 |
| `project_inodes` | 16384 | 每个项目或普通聊天工作目录的 inode 硬配额（文件、目录等）。 |
| `foreground_slots` / `background_slots` | 2 / 10 | 前台、后台的独立并发名额。 |

这些额度由[节点配置](config.py)读取，[运行时](runtime.py)同时用于创建容器、核验实际限制及设置项目配额。[冒烟测试](smoke.py)按当前配置验证卷内能正常写入，并拒绝超额写入。上传、命令时长、输出和进程数限制保持不变。

例如，需要给单个任务分配更多计算和存储资源时，可以使用以下配置。前后台合计最多 10 个容器，需为系统和其他服务预留足够资源，并根据实际存储需求选择新卷容量：

```toml
[sandbox]
cpu_millis = 1000
memory_mib = 1024
disk_mib = 1024
project_mib = 2048
project_inodes = 65536
foreground_slots = 4
background_slots = 6
```

这是已有配置段的部分字段，请保留令牌、镜像、账号及工作区等配置。

## 让沙箱命令联网

在执行节点的 `sandbox_service/sandbox.toml` 中，编辑已有的 `[sandbox]` 段：

```toml
[sandbox]
network_mode = "moegal-egress"
```

新配置模板使用 `moegal-egress`。已有配置缺少这个字段时沿用离线模式，也可以显式填写 `"none"`。选项适用于该节点所有用户的前台命令和后台任务。curl、Python 和其他进程都使用容器的网络。

如果 curl 报 `Could not resolve host`，且容器内的 `/etc/resolv.conf` 指向无应答的 `127.0.0.11`，可以在同一段添加 `dns_servers = ["192.0.2.53"]`，将示例地址换成从网桥可达的上游 DNS。支持一到三个 IP，防火墙需放行到这些地址的 UDP 和 TCP 53 端口。服务启动后将指定地址写入只读挂载的 `/etc/resolv.conf`；省略此项时使用 Docker 默认解析器。

等当前任务结束后，在仓库根目录运行以下命令。`install` 重建含 curl 的镜像，按需创建专用 Docker 网桥并重启协调器。[镜像](Dockerfile) · [安装逻辑](install.py) · [网络模式校验](runtime.py)

```sh
sudo python3 deploy.py sandbox install
sudo sandbox_service/.venv/bin/python -m sandbox_service.smoke
```

联网模式下，冒烟测试分别在前台项目沙箱和后台会话沙箱中通过 curl 访问 `https://example.com/`，同时验证 DNS 和 TLS。离线模式下，测试检查 curl 能启动、容器只有回环网卡且外部地址不可达。

网桥关闭同桥容器之间的直接通信。沙箱能访问哪些宿主机、内网和公网地址取决于节点的路由和防火墙。仅允许公网访问的部署应在宿主机或网络出口限制目标地址，包括节点自身、内网和云元数据服务，并放行所需的 DNS 和公网流量。

## 已有工作区迁移与回退

先在独立的 XFS 测试卷验证两种模式与配额。切换时停止 Filesystem 与 Sandbox，确认已无带 `moegal.turn` 标签的容器。在暂挂的新卷上用 `rsync -aHAX --numeric-ids` 复制整个工作区（含隐藏项），再用 `rsync -aHAXnci --numeric-ids` 比较文件内容、属主和权限。将新卷改挂到原路径并按卷镜像路径更新 fstab。保留原目录的数据。对已有活跃项目调用协调器受鉴权的 `PUT /quota/{owner}/{project}` 初始化配额，检查服务状态后重新开放访问。

回退时先停止两个服务并排空容器，将新卷中的当前文件、删除状态与权限同步到回退目录。使用单独的只读备份保留切换前数据，核对校验和以及删除差异后再切换挂载。回退至无沙箱的旧版还需要关闭 Harness 的沙箱开关。直接卸载新卷会隐藏切换后用户的修改。

## 运维与验收

`python3 deploy.py sandbox start` 在前台启动，`install` 更新常驻服务，`status` 检查带鉴权的协调器。更新时拉取 Git、重新运行 `install`，用 `journalctl -u moegal-sandbox` 查看启动与回收错误。执行节点将工作目录挂到 `/workspace`，将原件目录独立只读挂到 `/workspace/user_upload/`。协调器在执行命令前核对挂载的来源、目的和读写标志。升级需同步更新文件网关，见 [Filesystem 升级说明](../filesystem_service/README.md#上传原件与升级)。

运行上面的 [smoke](smoke.py) 会创建一次性项目和会话，使用真实容器验证原件只读、跨轮次和前后台的文件交接、隔离、硬配额和退出码，最后清理测试目录。

OpenSandbox Server 和 SDK 固定为 1.3.0，负责创建、限时和销毁容器。协调器通过宿主 Docker exec 管道收取输出。每次执行前会核验实际连接的网络、gVisor、非特权身份、无 capabilities、挂载源和配置的 CPU、内存、写层额度，以及固定的 128 个 PID 限制。控制面和协调器都只监听执行节点的回环地址。命令标识先落盘再执行，Harness 不自动重发结果不明的命令。协调器启动时回收遗留容器，确认清理后才释放项目租约。
