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

[native.task_timeouts]
"example.task" = 3600
```

用实际任务类型、可执行文件绝对路径和固定参数替换示例值，重启 Harness。任务类型中包含点时保留引号，`shell` 和 `windows.shell` 由系统保留。可选的 `task_timeouts` 只接受已登记的类型，数值为正整数秒。上例让该程序运行最多一小时，其余本机后台任务仍用默认时限。

本机普通聊天和本机项目都能由服务端工具调用 [RunJobs.submit_task](../moegal_factory/chat/jobs.py)。登记程序不会自动给模型添加新工具。切换到云端后，不会将云端文件发给本机执行。

## 专用程序的进程协议

[本机执行器](../moegal_factory/jobs/native.py)在数据库确认任务进入运行状态后，通过[工作区管理器](../moegal_factory/workspaces/store.py)核对账号、会话和项目，以原工作区根目录启动 [NativeWorker](runner.py)。子进程沿用固定启动参数，环境仅保留系统目录变量，并将 `TEMP`、`TMP` 和 `TMPDIR` 指向随进程回收的独立临时目录。程序需要的解释器、依赖和资源请使用明确路径。请勿把中间文件写进工作区根目录。

服务端工具传入 `inputs` 或 `output_directory` 即启用文件协议。以下示例按附件 ID 处理一个上传原件。

```python
receipt = await jobs.submit_task(
    "example.task", {"quality": "high"}, "导出模型",
    inputs=[{"upload_id": upload_id}], output_directory="角色/模型",
)
```

标准输入是单个 UTF-8 JSON 对象，上限 256 KiB。程序可以直接打开 `inputs[0].path`。以下为示意值。

```json
{
  "job_id": "b3f5e6ba-e51f-40cb-8bdb-a3154607a89a",
  "workspace": {"kind": "session", "environment": "windows"},
  "inputs": [
    {"path": "user_upload/原件.glb", "version": "9da8", "size": 525336576, "media_type": "model/gltf-binary"}
  ],
  "output_directory": "角色/模型",
  "parameters": {"quality": "high"}
}
```

- [输入解析](../moegal_factory/workspaces/tasks.py)最多接收 64 项。原件用 `upload_id` 核对所属账号、会话或项目及位置。普通文件用 `path`，可附带 `version`，也可以直接传入上次成功任务的 `result.outputs` 条目。指定版本时，文件有变动会在程序启动前报错。仅传路径时读取启动时的当前文件。
- 输出目录为工作区相对路径，用 `/` 分隔。缺少的目录由 Harness 创建，空字符串表示根目录。请在写入完成并关闭文件后再声明结果。需要避免留下半成品时，程序可以先写临时文件，再移到普通输出目录。
- 文件协议禁止用路径直接引用上传原件，禁止把 `memory` 当作输入或输出，禁止写入 `user_upload`。这些检查只约束任务接口。本机进程没有沙箱隔离，登记的程序仍需自行遵守文件约定。

### 进度和日志

标准错误流使用 UTF-8，写完一行及时刷新。下面三行分别更新阶段、更新百分比、追加日志。

```text
{"stage":"整理网格","completed":1,"total":4}
{"progress":35}
已完成第一批网格。
```

阶段名最多 128 字符，已完成数不能超过总数，总数为 1 到 1,000,000 的整数。阶段事件自动换算百分比，也可以直接报告 0 到 100 的整数进度。其他行按日志处理，长行按 8 KiB 分块，最多保留最近 16 个日志块。进度和日志可在[任务面板](../docs/frontend/tasks.md#查看进度和输出文件)查看。

### 完成和失败

标准输出只写一个 JSON 对象，最大 1 MiB，随后以状态码 0 退出。程序只需声明相对路径和可选的文件用途，最多 64 个文件。大小、媒体类型和版本由 Harness 核验。没有文件时只返回 `result` 对象。

```json
{
  "result": {"needs_review": true, "warnings": ["请检查模型朝向。"]},
  "outputs": [{"path": "角色/模型/head.glb", "role": "model"}]
}
```

专业程序可返回 `{"result":{"error_type":"dependency","message":"缺少处理器"}}` 表示失败。可用类别为 `input`、`dependency`、`execution`。程序异常退出、回执无效或超长时任务失败。只有文件核验全部通过才登记结果，交付失败会标记 `delivery`。失败或取消不会回滚已经写到磁盘的文件。

旧工具未指定文件参数时，标准输入仍是原参数对象。原有项目文本产物 `artifacts` 继续使用[旧协议](../docs/backend/agent/tasks.md#统一任务结果与项目产物)，与 `outputs` 分开使用。

## 运行与验证

`workspace_root` 可以是绝对路径，也可以相对于仓库根目录。本机后台任务的并发数可设为 1 到 4，默认时限可设为 1 到 600 秒。前台 PowerShell 命令的时限为 60 秒。取消、超时和正常关闭 Harness 会[回收进程树](process.py)。重启后，排队任务仍用原工作区，原来运行中且没有终态的任务标记为中断。切换环境或移除登记程序后，仍可在原会话查看保存的结果和日志。

在仓库根目录运行以下测试。第一条检查进程管理和真实 PowerShell 命令。第二条使用[独立测试库](../docs/operations/deployment.md#开发验证)和临时项目，自动登记[测试专用程序](../tests/fixtures/native_task.py)，验证切换环境、任务路由与恢复。真实 PowerShell 用例在缺少 Windows 或 PowerShell 时自动跳过。

```powershell
uv run --locked python -m unittest tests.test_native_process tests.test_native_executor tests.test_windows_runner
uv run --locked python -m unittest tests.test_native_flow tests.test_native_assets tests.test_job_executors tests.test_execution_environment
```

另有 [501 MiB 模拟模型测试](../tests/test_native_assets.py)，需要约 1 GiB 临时空间。它通过真实上传接口分块发送文件，由[测试程序](../tests/fixtures/native_assets.py)分块复制，并核对下载首尾字节。测试结束后清理临时工作区。

```powershell
$env:MOEGAL_TEST_LARGE_NATIVE = "1"
try {
    uv run --locked python -m unittest tests.test_native_assets.NativeAssetTests.test_large_model_stream
} finally {
    Remove-Item Env:MOEGAL_TEST_LARGE_NATIVE
}
```
