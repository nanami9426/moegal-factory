# 接入 MCP 工具

[Agent 工具](README.md) · [后台任务](tasks.md) · [部署与开发验证](../../operations/deployment.md)

MCP 是 Agent 发现并调用工具的标准协议。服务提供工具名、说明和参数。Harness 根据本轮执行环境连接服务，决定哪些调用进入后台队列，并核对工具声明的文件。默认没有配置 MCP 服务，PowerShell、Bash 和内置文件工具可独立使用。

## 本机 Windows

在 `harness.local.toml` 增加一个服务，按实际安装位置修改两个绝对路径，再重启 Harness。下面用仓库的[测试服务](../../../tests/fixtures/mcp_server.py)演示。测试服务只用于开发验证，依赖 `uv sync --locked` 安装的开发依赖。

```toml
[mcp.servers.demo]
transport = "stdio"
environment = "windows"
command = 'D:\vv\moegal_factory\.venv\Scripts\python.exe'
args = ['-I', '-B', 'D:\vv\moegal_factory\tests\fixtures\mcp_server.py']
background_tools = ["echo", "work", "copy"]
connect_timeout_seconds = 10
timeout_seconds = 600
max_concurrency = 1

[mcp.servers.demo.workspace_tools]
work = { inputs = "inputs", output_directory = "output_directory" }
copy = { inputs = "inputs", output_directory = "output_directory" }
```

在设置里选择「本地」，打开普通聊天或本机项目。可用下面两句话分别验证两种调用方式。

| 用户提问 | 预期行为 |
| --- | --- |
| 调用 `mcp_demo__peek`，传入 `text="你好"`，告诉我返回值。 | 当场返回文本和当前工作目录名。任务面板没有新任务。 |
| 调用 `mcp_demo__work`，传入 `inputs=[]`、`output_directory="验证"`、`report=true`。 | 返回任务编号。任务完成后可在原工作区和任务详情里查看 `验证/answer.txt`。 |

[配置校验](../../../moegal_factory/mcp/config.py)要求服务名以字母开头，最多 32 个字符，可包含字母、数字、连字符和下划线。双下划线用于区分服务和工具，服务名不能包含双下划线或以下划线结尾。工具名支持字母、数字、连字符和下划线。`mcp_服务名__工具名` 总长最多 64 个字符，不兼容的前台工具会被跳过。服务名也用于恢复排队任务，切换为不相关的服务时应使用新名字。

- `stdio` 只支持 Windows 工作区。Harness 按固定命令和参数启动服务，使用标准输入输出通信。程序使用 Harness 系统账号权限，**当前没有沙箱隔离。** 只登记可信程序。用解释器启动时，脚本也使用绝对路径，避免从工作目录加载同名文件。
- [工作区管理器](../../../moegal_factory/workspaces/store.py)为服务选定当前会话或项目目录。每轮发现工具并在前台复用该连接。后台每项任务另开一个连接，使用独立的临时目录，退出后回收。工具不能依赖上次连接中的内存状态。
- `background_tools` 填服务提供的原始名称，未列出的工具直接调用。`max_concurrency` 控制该服务的后台并发数，默认 1。默认连接、发现工具各限时 10 秒，调用限时 600 秒，排队不计时。设置 `enabled = false` 可停用服务。

## 工具声明顺序

每轮重新发现工具时，Harness 保留内置工具的注册顺序，随后按服务名升序列出 MCP 工具组。各组先过滤不可用工具并处理后台声明，再按工具原名升序排列。两级排序都区分大小写，沿用 Python 字符串顺序。声明排序不改变前后台分流或工具的执行顺序。

例如，配置里先写了 `render` 再写 `assets`，两个服务都先返回 `peek` 再返回 `count`。只要四个工具都可用，模型看到的声明顺序就是 `mcp_assets__count`、`mcp_assets__peek`、`mcp_render__count`、`mcp_render__peek`。仅调换配置表或工具列表的顺序不会打乱这段[缓存前缀](context.md#缓存与续行)。若发现工具时服务已离线，本轮会跳过该服务。[工具装配](../../../moegal_factory/mcp/toolsets.py)

## Streamable HTTP

```toml
[mcp.servers.cloud]
enabled = false
transport = "streamable_http"
environment = "sandbox"
url = "https://example.com/mcp"
token = ""
background_tools = ["count"]
```

将地址换成已部署的服务，按需填写 Bearer 令牌，再启用。令牌由连接层发送，不写进模型参数或任务配置快照。请在可信网络或 HTTPS 上连接服务。地址不接受凭据、查询参数和片段。

云端示例填入 `harness.cloud.toml`。每个实例只允许启用与自身位置一致的服务，位置冲突时拒绝启动。`environment` 决定哪个环境能发现并提交该服务的工具。云端应填写已在沙箱中执行任务的服务地址。HTTP 连接本身不创建沙箱，也不会自动挂载或同步工作区。服务端负责隔离不同用户的调用。服务不可用时本轮跳过该服务，不会切换到本机执行。取消或超时结束 Harness 侧调用，远端计算是否停止取决于服务端。

## 文件输入与结果

普通 MCP 工具直接使用自己定义的参数。对于本机后台文件工具，`workspace_tools` 可把两个参数映射到工具的实际参数名。只需要核验输出文件时可填写 `work = {}`。HTTP 服务不支持此映射。

例如，向上面的 `mcp_demo__copy` 提交以下参数，把 `upload_id` 换成当前工作区的附件 ID。

```json
{
  "inputs": [{"upload_id": "00000000-0000-4000-8000-000000000001"}],
  "output_directory": "角色/副本",
  "title": "模型副本"
}
```

[输入校验](../../../moegal_factory/workspaces/tasks.py)在实际调用前解析附件 ID，也接受普通文件的 `path` 和可选 `version`。服务收到的是相对路径、大小、版本、媒体类型和可选用途。普通输出目录可按需创建。文件参数和结果声明不能绕过上传原件、记忆目录或路径边界的检查。工作区校验适用于这些引用，不能限制本机程序的系统权限。

服务可以返回标准 MCP 文本或结构化内容。例如 `work` 将以下字段放在 `structuredContent` 顶层即可声明文件。

```json
{"outputs":[{"path":"验证/answer.txt","role":"report"}],"warnings":["请检查内容"],"needs_review":true}
```

[结果适配](../../../moegal_factory/mcp/results.py)提取文件声明，[调度器](../../../moegal_factory/jobs/queue.py)统一核对路径、版本和大小。界面、Agent 和下一步任务复用相同的[文件引用](tasks.md#统一任务结果与项目产物)。没有映射的工具返回同名业务字段时，结果保留在 `data` 下，不产生文件引用。后台调用参数上限为 256 KiB，结果 JSON 上限为 1 MiB，不保存内嵌媒体正文。模型等大文件直接在工作目录中读写。

## 升级和恢复

旧配置中的 `[native.tasks]` 和 `[native.task_timeouts]` 不再生效，可删除。`[native]` 继续配置工作区根目录和后台 PowerShell 命令。旧程序需要提供 MCP 服务后再登记。旧任务保留结果和日志，未完成的旧程序任务标为中断。

[工具装配](../../../moegal_factory/mcp/toolsets.py)使用 Pydantic AI 的 `MCPToolset` 发现工具和分流调用。[执行器](../../../moegal_factory/jobs/mcp.py)在运行状态落库后通过[独立客户端](../../../moegal_factory/mcp/client.py)调用工具。重启时仅恢复仍匹配原服务、工具和执行环境的排队项。执行中断或回执不明的调用不会自动重放。进度来自 MCP 进度通知，日志来自服务发送的日志通知，任务保存最近 16 条记录。

## 怎么验证

运行 `uv run --locked python -m unittest tests.test_mcp_order` 即可离线验证排序，无需数据库。[双协议测试](../../../tests/test_mcp_order.py)分别反转工具和服务的顺序，比较上游请求中的工具列表、历史消息前缀和轨迹指纹，再移除一个工具确认列表会更新。

在仓库根目录配置[独立测试库](../../operations/deployment.md#开发验证)后运行。测试使用临时工作区和回环 HTTP 服务，无需接入外部业务服务。

```powershell
uv run --locked python -m unittest tests.test_execution_environment tests.test_mcp_http tests.test_mcp_flow tests.test_mcp_assets tests.test_native_executor
```

[聊天入口测试](../../../tests/test_execution_environment.py)核对动态工具、任务面板与对话轨迹。[HTTP 测试](../../../tests/test_mcp_http.py)覆盖认证、进度和断线。[队列测试](../../../tests/test_mcp_flow.py)覆盖恢复、取消和 Windows 子进程回收。运行 [501 MiB 模型测试](../../../tests/test_mcp_assets.py)需要约 1 GiB 临时空间。

```powershell
$env:MOEGAL_TEST_LARGE_MCP = "1"
try {
    uv run --locked python -m unittest tests.test_mcp_assets.MCPAssetTests.test_large_model_stream
} finally {
    Remove-Item Env:MOEGAL_TEST_LARGE_MCP
}
```
