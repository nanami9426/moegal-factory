# 系统架构与请求链路

[项目 Wiki](README.md)

## 本机与云端怎样协作

本机入口把两个独立服务展示在同一个界面。每个服务各有一套数据库、用户、模型配置、任务调度和工作区。项目、普通聊天和任务按所属实例读写，本机不直连云端数据库。两个服务使用同一份 Python 源码。[部署与验证](operations/deployment.md#双库与云端启动)

```mermaid
flowchart LR
    UI["React 工作台"] --> Client["按来源和账号创建的 API 客户端"]
    Client -->|"/api/local"| Local["本机 Harness"]
    Client -->|"/api/cloud"| Proxy["本机同源代理"]
    Proxy -->|"HTTP 与事件流"| Cloud["云端 Harness"]
    Local --> LDB[("本机 SQLite")]
    Local --> Windows["工作目录、PowerShell、本机 MCP"]
    Cloud --> CDB[("云端 PostgreSQL")]
    Cloud --> Linux["Filesystem、Sandbox、云端 MCP"]
```

1. [入口配置](../moegal_factory/profiles.py)确定运行模式。[应用工厂](../moegal_factory/app.py)通过[数据库入口](../moegal_factory/database.py)选择存储，在恢复任务前[验证归属与调度权](backend/storage.md#存储接口与事务)。同一套业务表只允许一个调度进程。
2. [身份管理](../frontend/src/auth/AuthGate.tsx)先恢复本机身份，云端登录独立进行。[客户端](../frontend/src/api/client.ts)为请求、SSE、上传和下载选择相同的来源。[云端代理](../moegal_factory/gateway.py)只向固定站点转发云端业务请求，分别处理两端的登录 Cookie。
3. [聊天状态](../frontend/src/chat/libraries.tsx)按来源和账号分开保存。新建普通聊天时，右上角和设置页共用浏览器保存的默认位置，页面地址不包含来源。打开已有记录时会在浏览历史中保存账号归属，新标签页则通过已加载的会话或项目目录核对归属。侧栏按项目归组，合并两边的普通聊天并按活动时间排序。[任务总览](../frontend/src/chat/task-index.tsx)按归属跳回原会话。云端退出、断线或切换账号时，本机草稿和上传仍可继续。
4. 云端调度、保存结果和自动续答由云端 Harness 持续执行。验证时关闭本机 Harness，等待云端任务结束，再登录检查是否只有一次终态续答。[双实例测试](../tests/test_dual_runtime.py) · [浏览器验证](../frontend/tests/dual-runtime.spec.ts)

## Windows 桌面入口

[Tauri 2 桌面宿主](../frontend/src-tauri/src/main.rs)用 WebView2 打开同一套 React 工作台。常规运行时页面由本机 Harness 托管，开发时由 Vite 代理接口。聊天、文件和双端身份仍走 HTTP 与 SSE。起停命令只开放给内嵌状态窗口。主窗口与本机服务配对后，才可通过[原生文件接口](operations/native-files.md#实现和验证)请求打开、定位、保存和复制素材。

[生命周期管理器](../frontend/src-tauri/src/lifecycle.rs)通过[父子进程管道](../moegal_factory/desktop.py)确认本机服务就绪并请求退出。关窗仅隐藏主窗口。退出时检查自有服务的任务、回复和上传。由 IDE 或终端单独启动的服务仍由原进程管理。[启动、调试与验证](operations/desktop.md)

## 单个 Harness 的内部链路

用户在项目里发送「把角色设定保存到文件」时，浏览器负责提交和展示，所属 Harness 选择模型、校验权限和执行工具。下图汇总代码支持的两种执行路径，独立实例只装配自己一侧的能力。下面列出的接口路径均相对于当前服务。

```mermaid
flowchart LR
    UI["浏览器 WebUI"] -->|"HTTP 请求"| API
    subgraph Harness
        API["FastAPI 路由"] --> Sessions["会话服务"]
        Sessions --> Agent["ChatRun 与工具"]
        API -->|"文件面板与上传"| Files["Workspace Manager · Workspaces"]
        Agent --> Files
        Agent --> Jobs["Job Manager · JobQueue"]
        Jobs -->|"工作区位置与输出文件"| Files
        Jobs -->|"按任务类型分发"| Executors["执行器注册表"]
        Jobs -->|"任务通知"| Sessions
    end
    Sessions -->|"快照与 SSE 增量"| UI
    Sessions --> DB[("本机 SQLite 或云端 PostgreSQL")]
    Jobs --> DB
    Agent -->|"Responses 或 Chat Completions"| Model["一个或多个上游模型服务"]
    Agent -->|"web_search 和 web_fetch"| Web["DeepSeek Search 和 Fetch API"]
    Files -->|"云端工作区"| FS["Filesystem 网关"]
    Files -->|"本机工作区"| Local["进程内文件接口"]
    Local --> Disk[("Windows 工作目录")]
    Worker --> Disk
    Agent -->|"云端前台 Bash"| SB["Sandbox 节点"]
    Agent -->|"本机前台 PowerShell"| Worker["Windows 本机进程"]
    Executors -->|"shell · 沙箱执行器"| SB
    Executors -->|"windows.shell"| Native["Native Executor"]
    Agent -->|"直接调用"| MCP["MCPToolset"]
    Executors -->|"mcp.服务.工具"| MCPJobs["MCP Executor"]
    MCPJobs -->|"校验工作区引用"| Files
    MCPJobs -->|"独立连接"| MCP
    MCP -->|"stdio"| LocalServer["Windows MCP 服务"]
    LocalServer --> Disk
    MCP -->|"Streamable HTTP"| NetworkServer["已部署的 MCP 服务"]
    Native -->|"绑定工作区"| Files
    Native --> Worker
    Worker -->|"命令结果"| Native
    FS -.->|"启用共享卷配额时"| SB
    FS --> Volume[("会话目录、项目目录与上传原件")]
    SB -->|"挂载"| Volume
    SB --> Queue[("SQLite 队列与日志")]
```

Harness 按模型 ID 中的供应商名称选择接口。OpenAI 的请求发往 `/responses`，DeepSeek 和其他供应商的请求发往 `/chat/completions`。两条链路共用本地历史、工具、压缩和轨迹，网页通过同一套会话接口收发消息。[上游模型配置](operations/deployment.md#上游模型配置)

配置 DeepSeek 官方密钥后，[联网工具](backend/agent/web.md)通过单独的 HTTP 客户端发送搜索词或目标网址。当前聊天模型接收搜索摘要或网页正文，浏览器通过会话快照接收[来源卡片](frontend/chat.md#联网搜索与来源)。这条链路无需启动沙箱。

浏览器用[账号偏好](backend/sessions.md#模型显示偏好)过滤聊天选择框中的模型。[模型设置页](frontend/chat.md#设置模型显示)读取完整目录，向 Harness 提交隐藏项。所属服务的数据库按账号保存这些 ID，新增模型自动可见。

浏览器根据模型目录列出[可选的思考强度](frontend/chat.md#选择思考强度)，从账号偏好恢复该模型上次的选择。发送时，Harness [校验档位](backend/sessions.md#模型思考强度)并把它和模型一起写入本轮快照。队列和后台续答沿用快照，后续调整偏好只影响新提交。

账号头像由浏览器在本地[裁剪](frontend/chat.md#更换头像)。Harness 通过[账号头像接口](backend/sessions.md#账号头像)校验并保存到所属实例的数据库。头像独立于项目和聊天附件，删除项目或聊天不会影响头像。

## 从点击发送到收到回复

1. `ChatComposer` 将输入交给 `useChat.send`。前端把轮次 ID 和待发送内容记到当前标签页，调用 `PUT /sessions/{id}/turns/{turn_id}`。同一提交重送时沿用 ID，页面可将回执与本地提交匹配。[提交与匹配](../frontend/src/chat/submissions.ts) · [标签页恢复](../frontend/src/chat/tab-state.ts) · [聊天协调](../frontend/src/chat/use-chat.ts)
2. `Sessions.submit` 校验归属、保存提问并安排本会话的执行顺序。轮到它时，`ChatRun.stream` 使用该轮选定的模型。同步客户端可用 `POST /chat` 进入 `Sessions.reply`。当前部署由同一个 Harness worker 协调会话中的事件与任务。[聊天路由](../moegal_factory/chat/routes.py) · [会话服务](../moegal_factory/chat/service.py)
3. Harness 为本轮装配可用工具，每次模型请求前传递任务通知并按需压缩历史。网页轮次保存工具执行边界和结果检查点，无固定模型请求次数上限。模型调用 `write_file` 时，工具经文件客户端把相对路径、正文和预期版本交给项目所在位置的文件接口，写入结果返回模型。项目 Agent 也能按需读写共享记忆，并通过版本校验删除单个记忆文件。[网页文件面板](frontend/projects.md#在文件面板整理素材)和 Agent 通过 Workspace Manager [管理普通文件和目录](backend/filesystem/README.md#文件和目录操作)。项目记忆在面板中只读。[Agent 工具](backend/agent/README.md) · [文件版本校验](backend/filesystem/README.md#两个聊天同时修改怎么办) · [项目记忆](backend/agent/memory.md) · [上下文管理](backend/agent/context.md)
4. WebUI 订阅 `GET /sessions/{id}/events`。连接和重连先收到会话快照，再按轮次合并思考和正文增量。服务端保存完成的回复并推送更新，浏览器据此恢复历史或继续显示当前输出。[历史组装](../moegal_factory/chat/history.py) · [SSE 输出](../moegal_factory/chat/events.py) · [订阅](../frontend/src/chat/use-session-stream.ts) · [消息展示](../frontend/src/chat/chat-thread.tsx)

发送图片时，文件服务保存原件并识别格式，Harness 在接纳轮次时按发送顺序编号。会话历史与检查点保存引用。正式回复和压缩摘要按各自的消息范围读取图片，使用相同的张数与体积限制。图片超限时按批次把旧图换成文字提示，文字压缩仍由上下文用量独立触发。工具 `read_image` 可在末尾追加一张新图，前台沙箱启动后通过该轮容器读取项目或普通聊天工作目录。[多图输入](backend/agent/context.md#图片输入与历史图片) · [上传原件](backend/filesystem/uploads.md)

## 命令在哪里执行

首页右上角和[设置 → 执行环境](frontend/chat.md#选择执行环境)共同决定新建时的默认位置。[会话服务](../moegal_factory/chat/service.py)从当前实例取得位置，由[工作区管理器](../moegal_factory/workspaces/store.py)核对项目、附件和普通聊天的归属。排队、中止恢复和后台续答沿用原位置。[ChatRun](../moegal_factory/harness/run.py) 把环境写进模型指令，[工具装配](../moegal_factory/harness/tools.py)只接入对应的命令工具。不可用时不会改派。

| 选择 | 前台 `run_command` | 后台 `submit_command` | 文件位置 |
| --- | --- | --- | --- |
| 云端沙箱 | `ShellTurn` 请求 Linux 沙箱执行 Bash | `shell` → Sandbox Executor | 会话或项目目录挂到 `/workspace`，原件只读 |
| 本地 | `WindowsTurn` 启动 PowerShell | `windows.shell` → Native Executor | 本机工作目录，上传原件在 `user_upload/`，文件工具可见命令生成的文件 |

分别新建本机和云端聊天，让 Agent 报告工作目录。改变默认位置后重开原聊天，核对指令、工具调用和卡片标注。自动验证见[双实例测试](../tests/test_dual_runtime.py)。

## 后台任务的分发与结果

[JobQueue](../moegal_factory/jobs/queue.py) 承担 Job Manager 的职责。它先登记任务，再按[服务端路由表](../moegal_factory/jobs/registry.py)选择执行器。执行器共享 [JobExecutor 接口](../moegal_factory/jobs/executors.py)。实线表示内置执行路径，虚线表示可以通过注册表接入的适配器接口。项目没有随附远程 Worker 或第三方 API 的具体客户端。

```mermaid
flowchart LR
    M["Job Manager"] --> S["Sandbox Executor"]
    M --> N["Native Executor"]
    M --> C["MCP Executor"]
    M -.-> R["Remote Worker 接口"]
    M -.-> T["第三方 API Executor 接口"]
    S --> O["统一任务结果"]
    N --> O
    C --> O
    R -.-> O
    T -.-> O
    O -->|"核验输出引用"| P["普通聊天或项目文件"]
    O --> F["前端任务面板"]
    O --> A["Agent 工具调用"]
    A -->|"提交与查询"| M
```

[本机 PowerShell](../moegal_factory/jobs/windows.py) 和 [MCP 标准输入输出服务](backend/agent/mcp.md) 通过 [Workspaces.local_task](../moegal_factory/workspaces/store.py) 进入本轮普通聊天或项目的工作目录，以 Harness 系统账号权限运行，当前没有沙箱隔离。大型文件直接在磁盘上处理。[统一结果处理](backend/agent/tasks.md#统一任务结果与项目产物)核对输出路径、大小和版本，把同一份文件引用送回面板和 Agent。

[MCP 工具装配](../moegal_factory/mcp/toolsets.py)只连接当前执行环境的服务。短工具直接调用，后台工具经 [MCP 执行器](../moegal_factory/jobs/mcp.py) 独立连接。任务记录分别保存执行环境、服务标识和工具类型。切换环境不改派已有任务。Streamable HTTP 不会挂载工作区，云端服务的沙箱隔离由部署端提供。验证见 [MCP 测试](backend/agent/mcp.md#怎么验证)。

## 从后台命令到原会话续答

1. Agent 调用 `submit_command` 时，Harness 把任务编号、所属会话、类型和执行器写入当前实例的业务库。本机后台命令由 [Native 执行器](../moegal_factory/jobs/native.py) 调度。云端命令 `shell` 由 [Sandbox 执行器](../moegal_factory/jobs/sandbox.py) 提交。WSL 和远程 Linux 节点使用同一套接口。节点在 SQLite 保存队列和近期日志，拿到名额后启动独立容器。[任务提交与回执](backend/agent/tasks.md#从提交到自动续答)
2. [工作区管理器](../moegal_factory/workspaces/store.py)按账号、执行环境和会话或项目编号确定文件归属。Sandbox 把同一目录挂到前后台容器的 `/workspace`，原件单独只读挂到 `/workspace/user_upload/`。每个普通聊天和项目各有一份工作目录配额。云端前台命令启动后，[同轮文件工具复用该沙箱](backend/sandbox/README.md#命令之后继续用文件工具)，其他聊天和网页仍通过网关访问。命令写出的图片、文档可跨轮从网页面板预览。大文件按需[分段读取和下载](backend/filesystem/README.md#文件信息与大文件下载)，本机直接读文件句柄，云端通过文件网关转发字节流。[沙箱挂载与租约](backend/sandbox/README.md#工作目录与租约) · [上传原件](backend/filesystem/uploads.md)
3. Agent 用 [`cancel_task`](backend/agent/tasks.md#取消单个后台任务) 或用户从任务面板结束单个任务时，[调度器](../moegal_factory/jobs/queue.py) 校验账号和会话，向原执行器请求取消。任务若已完成，保留实际结果。
4. 调度器通过任务登记时的执行器查询状态，将终态和结果快照存入所属业务库。禁用 Sandbox 后，原会话仍可查阅已保存的结果。模型仍在工作时，尚未通过工具读到的结果进入下一次模型请求。Agent 可在 Harness 等待任务状态变化，不消耗模型请求。会话正常结束并空闲时，Harness 可以唤醒原会话续答。异常中断的轮次由用户手动恢复。网页重连后可看[任务详情](frontend/tasks.md)，也可以在[对话轨迹](frontend/trajectory.md)核对模型收到的通知。

流式提交和重连分别有[服务端用例](../tests/test_streaming.py)和[浏览器用例](../frontend/tests/streaming.spec.ts)。要验证关闭页面后任务仍可续答，见[后台任务测试](../tests/test_background_jobs.py)。运行方式见[开发验证](operations/deployment.md#开发验证)。
