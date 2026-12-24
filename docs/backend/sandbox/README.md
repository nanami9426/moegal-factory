# 沙箱执行与项目卷

[后端](../README.md) · [Agent 任务工具](../agent/tasks.md) · [网页任务面板](../../frontend/tasks.md)

选择「云端沙箱」并在 Harness 开启 `sandbox.enabled` 后，Agent 可以在 Linux 沙箱的 `/workspace` 执行 Bash 命令。执行节点的 `sandbox.network_mode` 决定前台和后台命令能否联网。例如，启用 `moegal-egress` 后，让 Agent 执行 `curl -fsS --max-time 10 https://example.com/` 可读取网页正文，也可以用 Python 调用 API。节点配置和验收步骤见 [让沙箱命令联网](../../../sandbox_service/README.md#让沙箱命令联网)。

节点负责容器、命令队列、近期日志和回收。无论节点位于 WSL 还是远程服务器，前后台 Bash 命令都只能在沙箱里执行。关闭开关后，选择云端的对话没有命令工具，也不会改用本机。普通聊天可在[设置](../../frontend/chat.md#选择执行环境)切换到 Windows，已有云端项目仍在云端。Harness 负责把已鉴权的用户、会话和项目传给节点，并把结果关联回提问。[工具装配](../../../moegal_factory/harness/tools.py) · [节点接口](../../../sandbox_service/app.py)

联网沙箱可以通过节点的 `sandbox.dns_servers` 指定域名解析服务器。运行时只读挂载生成的 DNS 配置，并在执行命令前核对挂载来源和权限。[运行时实现](../../../sandbox_service/runtime.py)

节点的 CPU、内存、容器写层和项目硬配额可按主机容量配置，运行时会核验实际资源限制。[资源配置及验收](../../../sandbox_service/README.md#调整节点资源)。

如果第一次执行就提示“沙箱启动或执行失败”，随后同一轮提示“本轮执行已结束”，只有第一次调用送到了节点。Harness 在执行结果不确定时停止本轮命令，避免重复执行。可按[WSL 沙箱启动排查步骤](../../../sandbox_service/README.md#排查-wsl-沙箱启动失败)检查 gVisor，再在新一轮验证。

## 前台命令与后台任务

| | 前台 `run_command` | 后台 `submit_command` |
| --- | --- | --- |
| 适合的工作 | 本轮就要读到结果的短命令，每条最长 60 秒 | 动作导出等耗时命令，提交后当前轮可继续或结束 |
| Harness 如何调用 | `ShellTurn` 调用 `PUT /turns/{owner}/{turn}/commands/{call}`，同一轮复用沙箱 | Harness 先登记任务，再调用 `PUT /jobs/{owner}/{job}`。节点有名额就执行，满员则排队 |
| 如何取结果 | 本轮取得退出码、标准输出、标准错误和截断标记。回复结束时释放沙箱 | 每项任务有独立容器。节点在 SQLite 保存队列和近期日志，Harness 轮询状态并保存结果快照 |

[前台命令客户端](../../../moegal_factory/harness/shell.py) · [后台命令执行器](../../../moegal_factory/jobs/sandbox.py) · [节点任务队列](../../../sandbox_service/jobs.py) · [从结果快照到 Agent 续答](../agent/tasks.md#从提交到自动续答)

例如，同时在两个普通聊天里调用 `run_command("pwd")`，两个命令都可以立即获得独立沙箱。每个节点默认有两个前台名额，可配置 `sandbox.foreground_slots`。若两个聊天绑定同一项目，后一个会等待前一个释放项目。名额满时也会等待，Harness 最多重试 5 分钟；只有节点明确回复命令尚未登记时才会重试。[前台名额与项目租约](../../../sandbox_service/app.py) · [并行与中止验收](../../../sandbox_service/smoke.py)

## 工作目录与租约

[节点](../../../sandbox_service/workspace.py)把普通聊天的会话目录或项目的共享目录挂到容器的 `/workspace`。前台轮次和后台任务各有自己的容器，能读写同一工作目录。容器回收后，文件仍可从[文件面板](../../frontend/projects.md)打开。没有项目或会话编号的旧版内部请求仍使用临时目录。

前台沙箱持有工作区的独占租约，直到本轮沙箱释放。文件面板和其他会话在这期间可能看到「当前沙箱正在使用工作区」。后台命令仍可读取同一目录。修改目录的 `manage_file` 需等后台任务退出。通过面板管理普通文件或删除整个工作区，须等所有挂载释放。[文件网关锁](../../../filesystem_service/locking.py) · [工作区删除流程](../filesystem/README.md#会话绑定与项目删除)

### 命令之后继续用文件工具

在同一轮回复中，Agent 可以先用 `run_command` 处理素材，再用 `list_directory` 查看结果，用 `write_file` 保存说明。普通聊天和项目采用相同的路由。

1. 第一条前台命令前，云端文件工具访问 Filesystem。只写文本时无需启动容器。
2. 命令启动容器后，[Harness](../../../moegal_factory/harness/tools.py) 为本轮的文件调用绑定 [ShellTurn](../../../moegal_factory/harness/shell.py)。[节点](../../../sandbox_service/app.py)核对账号、项目、会话、轮次、挂载和独占标记，在同一个容器内执行[文件工具](../../../sandbox_service/turn_files.py)。读取图片仍用该容器的专用只读接口。
3. 命令和文件操作依次执行。轮次已关闭或执行结果不明确时，不会改用网关重放写入。新一轮可再次从工作区读取已保存的文件。

[工具分流测试](../../../tests/test_turn_routing.py) · [真实节点验证](../../../sandbox_service/README.md#同一轮里交替执行命令和文件工具)

上传原件位于独立目录，沙箱将它只读挂载到 `/workspace/user_upload/`。例如，在云端普通聊天执行 `cp user_upload/模型.glb 副本.glb`，下一轮执行 `ls -l 副本.glb` 可查看副本。删除这段普通聊天会一并清理原件和副本。[挂载与校验](../../../sandbox_service/runtime.py) · [原件归属与生命周期](../filesystem/uploads.md)

## 验证

[前台命令测试](../../../tests/test_sandbox.py)覆盖结果复用和沙箱释放，[后台任务测试](../../../tests/test_background_jobs.py)覆盖排队、日志分页、取消与重启恢复。真实节点的安装、配额、日志保留上限和挂载验收见 [Sandbox 运维说明](../../../sandbox_service/README.md)。

网页轮次异常中断后，可以[从执行检查点继续回答](../agent/README.md#长任务和中断恢复)。恢复时不会重新运行已确认的命令。新沙箱会挂载原有工作目录，旧容器的 `/tmp`、进程和临时安装的软件会随容器回收。沙箱自身的超时与命令配额不随模型请求次数限制的取消而改变。
