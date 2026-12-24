# Native Worker

[系统架构](../docs/architecture.md#后台任务的分发与结果) · [统一任务结果](../docs/backend/agent/tasks.md#统一任务结果与项目产物) · [部署](../docs/operations/deployment.md)

Native Worker 在运行 Harness 的 Windows 电脑上执行 PowerShell 命令，也能运行已登记的专用程序。后台任务复用 Harness 的队列，无需单独启动服务或开放端口。

**本机命令没有沙箱隔离。** 所有登录用户都能选择本机，命令以运行 Harness 的 Windows 系统账号权限访问和修改文件、调用已安装的软件、使用本机硬件。工作目录只决定启动位置，无法阻止命令访问其他目录。请只将这台 Windows 上的服务提供给可信用户。

## 运行本机命令

1. 在 Windows 上按[本地启动步骤](../README.md#启动本地-harness)运行 Harness。启动时优先查找 `pwsh.exe`，其次查找 `powershell.exe`。在 WSL 或 Linux 服务器上启动 Harness 时，即使浏览器在 Windows 上，也无法调用浏览器这台电脑的 PowerShell。
2. 在「设置 → 执行环境」选择本机 Windows，或[创建本机项目](../docs/frontend/projects.md#创建与筛选项目)。普通聊天按每次提交时的偏好执行。项目聊天固定跟随项目位置，修改偏好不会移动文件或切换正在运行的任务。
3. 发送「请用 PowerShell 执行 `Get-Location`，报告当前目录」，检查命令卡片中的执行环境和输出路径。若显示本机不可用，请检查运行 Harness 的系统和该进程的 `PATH`，安装 PowerShell 后重启 Harness。

普通聊天默认使用 `.local/windows/sessions/<账号 ID>/<会话 ID>/`，项目使用 `.local/windows/projects/<账号 ID>/<项目 ID>/`。同一项目中的会话共用本机目录，每次命令启动新的 PowerShell 进程，目录中的文件保留。本机上传的原件放在相应目录的 `user_upload/` 下，项目面板和文件工具与 PowerShell 共享此工作区。仅使用本机时可以留空云端文件令牌，仍需 PostgreSQL 存储账号、会话和文件索引。

[PowerShell 启动与进程回收](powershell.py) · [工作目录](../moegal_factory/jobs/windows.py) · [执行环境偏好](../docs/backend/sessions.md#执行环境偏好)

## 登记本机程序

执行 PowerShell 无需登记程序。需要接入遵守下文协议的专用程序时，编辑仓库根目录的 `harness.toml`。已有同名配置段时直接修改。

```toml
[native]
workspace_root = ".local/windows"
max_concurrency = 1
timeout_seconds = 600

[native.tasks]
"example.task" = ['D:\Tools\processor.exe', '--stdio']
```

用实际任务类型、可执行文件绝对路径和固定参数替换示例值，重启 Harness。任务类型中包含点时保留引号，`shell` 和 `windows.shell` 由系统保留。用户可在自己的本机项目会话中通过服务端 [RunJobs.submit_task](../moegal_factory/chat/jobs.py) 提交已登记的任务。登记程序不会自动给模型添加新工具。

## 专用程序的进程协议

[本机执行器](../moegal_factory/jobs/native.py)在数据库确认任务进入运行状态后，才调用 [NativeWorker](runner.py)。每项任务使用临时工作目录和固定程序参数。标准输入是本次任务的 UTF-8 JSON 参数对象，写完关闭，最大 256 KiB。子进程不会收到 Harness 的完整环境、数据库连接配置或会话提问。

程序用标准输出返回一个 JSON 对象，最大 1 MiB，然后以状态码 0 退出。下面是一个不产生文件的合法回执。

```json
{"result":{"count":1}}
```

只在有产物时增加同级的 `artifacts`。每项提供单个文件名 `name` 和文本 `content`，最多 16 个文件，每个最多 256 KiB。项目、任务编号和保存目录由 Harness 确定。详见[结果示例](../docs/backend/agent/tasks.md#统一任务结果与项目产物)。程序异常退出、回执无效或超长时，任务失败。标准错误不进入聊天日志。

## 运行与验证

`workspace_root` 可以是绝对路径，也可以相对于仓库根目录。本机后台任务的并发数可设为 1 到 4，时限为 1 到 600 秒。前台 PowerShell 命令的时限为 60 秒。取消、超时和正常关闭 Harness 会终止正在运行的本机进程。重启后，仍可执行的排队任务可以继续，原来运行中且没有终态的任务标记为中断。切换环境或移除登记程序后，仍可在原会话查看保存的结果和日志。

在仓库根目录运行以下测试。第一条检查进程管理和真实 PowerShell 命令。第二条使用[独立测试库](../docs/operations/deployment.md#开发验证)和临时项目，自动登记[测试专用程序](../tests/fixtures/native_task.py)，验证切换环境、任务路由与恢复。真实 PowerShell 用例在缺少 Windows 或 PowerShell 时自动跳过。

```powershell
uv run --locked python -m unittest tests.test_native_executor tests.test_windows_runner
uv run --locked python -m unittest tests.test_native_flow tests.test_job_executors tests.test_execution_environment
```
