# 系统架构与请求链路

[项目 Wiki](README.md)

用户在项目里发送「把角色设定保存到文件」时，浏览器负责提交和展示，Harness 负责选择模型、校验权限和执行工具，文件最终写入项目工作区。刷新页面后，浏览器可以从会话快照接回同一轮回复。

```mermaid
flowchart LR
    UI["浏览器 WebUI"] -->|"HTTP 请求"| API
    subgraph Harness
        API["FastAPI 路由"] --> Sessions["会话服务"]
        Sessions --> Agent["ChatRun 与工具"]
        API --> Files["文件客户端"]
        Agent --> Files
        Agent --> Jobs["后台任务调度"]
        Jobs -->|"按任务类型分发"| Executors["执行器注册表"]
        Jobs -->|"任务通知"| Sessions
    end
    Sessions -->|"快照与 SSE 增量"| UI
    Sessions --> DB[("PostgreSQL")]
    Jobs --> DB
    Agent -->|"Responses 或 Chat Completions"| Model["一个或多个上游模型服务"]
    Agent -->|"web_search 和 web_fetch"| Web["DeepSeek Search 和 Fetch API"]
    Files --> FS["Filesystem 网关"]
    Agent -->|"前台命令"| SB["Sandbox 节点"]
    Executors -->|"shell · 沙箱执行器"| SB
    FS -.->|"启用项目配额时"| SB
    FS --> Volume[("项目卷与上传原件")]
    SB -->|"挂载"| Volume
    SB --> Queue[("SQLite 队列与日志")]
```

Harness 按模型 ID 中的供应商名称选择接口。OpenAI 的请求发往 `/responses`，DeepSeek 和其他供应商的请求发往 `/chat/completions`。两条链路共用本地历史、工具、压缩和轨迹，网页通过同一套会话接口收发消息。[上游模型配置](operations/deployment.md#上游模型配置)

配置 DeepSeek 官方密钥后，[联网工具](backend/agent/web.md)通过单独的 HTTP 客户端发送搜索词或目标网址。当前聊天模型接收搜索摘要或网页正文，浏览器通过会话快照接收[来源卡片](frontend/chat.md#联网搜索与来源)。这条链路无需启动沙箱。

浏览器用[账号偏好](backend/sessions.md#模型显示偏好)过滤聊天选择框中的模型。[模型设置页](frontend/chat.md#设置模型显示)读取完整目录，向 Harness 提交隐藏项。PostgreSQL 按账号保存这些 ID，新增模型自动可见。

浏览器根据模型目录列出[可选的思考强度](frontend/chat.md#选择思考强度)，从账号偏好恢复该模型上次的选择。发送时，Harness [校验档位](backend/sessions.md#模型思考强度)并把它和模型一起写入本轮快照。队列和后台续答沿用快照，后续调整偏好只影响新提交。

账号头像由浏览器在本地[裁剪](frontend/chat.md#更换头像)。Harness 通过[账号头像接口](backend/sessions.md#账号头像)校验并保存到 PostgreSQL。头像独立于项目和聊天附件，删除项目或聊天不会影响头像。

## 从点击发送到收到回复

1. `ChatComposer` 将输入交给 `useChat.send`。前端把轮次 ID 和待发送内容记到当前标签页，调用 `PUT /sessions/{id}/turns/{turn_id}`。同一提交重送时沿用 ID，页面可将回执与本地提交匹配。[提交与匹配](../frontend/src/chat/submissions.ts) · [标签页恢复](../frontend/src/chat/tab-state.ts) · [聊天协调](../frontend/src/chat/use-chat.ts)
2. `Sessions.submit` 校验归属、保存提问并安排本会话的执行顺序。轮到它时，`ChatRun.stream` 使用该轮选定的模型。同步客户端可用 `POST /chat` 进入 `Sessions.reply`。当前部署由同一个 Harness worker 协调会话中的事件与任务。[聊天路由](../moegal_factory/chat/routes.py) · [会话服务](../moegal_factory/chat/service.py)
3. Harness 为本轮装配可用工具，每次模型请求前传递任务通知并按需压缩历史。网页轮次保存工具执行边界和结果检查点，无固定模型请求次数上限。模型调用 `write_file` 时，工具经文件客户端把相对路径、正文和预期版本交给 Filesystem，写入结果返回模型。项目 Agent 也能按需读写共享记忆，并通过版本校验删除单个记忆文件。网页文件面板经 Harness 只读访问同一份文件。[Agent 工具](backend/agent/README.md) · [文件版本校验](backend/filesystem/README.md#两个聊天同时修改怎么办) · [项目记忆](backend/agent/memory.md) · [上下文管理](backend/agent/context.md)
4. WebUI 订阅 `GET /sessions/{id}/events`。连接和重连先收到会话快照，再按轮次合并思考和正文增量。服务端保存完成的回复并推送更新，浏览器据此恢复历史或继续显示当前输出。[历史组装](../moegal_factory/chat/history.py) · [SSE 输出](../moegal_factory/chat/events.py) · [订阅](../frontend/src/chat/use-session-stream.ts) · [消息展示](../frontend/src/chat/chat-thread.tsx)

发送图片时，Filesystem 保存原件并识别图片格式，Harness 在接纳轮次时按发送顺序编号。会话历史与检查点保存引用；模型请求经过压缩与视觉预算后才从上传区或会话快照读取像素。工作区图片也可通过 `read_image` 进入同一视觉链路，前台沙箱启动后通过该轮容器读取项目或临时工作目录。[多图输入](backend/agent/context.md#图片输入与历史图片) · [上传原件](backend/filesystem/uploads.md)

## 从后台命令到原会话续答

1. Agent 调用 `submit_command` 时，Harness 把任务编号、所属会话、类型和执行器写入 PostgreSQL。命令类型 `shell` 固定由 [Sandbox 执行器](../moegal_factory/jobs/sandbox.py) 提交。WSL 和远程 Linux 节点使用同一套接口。节点在 SQLite 保存队列和近期日志，拿到名额后启动独立容器。[任务提交与回执](backend/agent/tasks.md#从提交到自动续答)
2. 在项目聊天中，Sandbox 把 Filesystem 管理的项目目录挂到容器的 `/workspace`，命令写出的文件可在网页面板预览。原件目录单独只读挂到 `/workspace/user_upload/`。配置 XFS 配额时，Filesystem 还会调用 Sandbox 的配额接口，为项目文件和原件设置共同的空间上限。[沙箱挂载与租约](backend/sandbox/README.md#工作目录与租约) · [上传原件](backend/filesystem/uploads.md)
3. [调度器](../moegal_factory/jobs/queue.py) 通过任务登记时的执行器查询状态，将终态和结果快照存入 PostgreSQL。禁用 Sandbox 后，原会话仍可查阅已保存的结果。模型仍在工作时，通知进入下一次模型请求。Agent 可在 Harness 等待任务状态变化，不消耗模型请求；会话正常结束并空闲时，Harness 可以唤醒原会话续答。异常中断的轮次由用户手动恢复。网页重连后可看[任务详情](frontend/tasks.md)，也可以在[对话轨迹](frontend/trajectory.md)核对模型收到的通知。

流式提交和重连分别有[服务端用例](../tests/test_streaming.py)和[浏览器用例](../frontend/tests/streaming.spec.ts)。要验证关闭页面后任务仍可续答，见[后台任务测试](../tests/test_background_jobs.py)。运行方式见[开发验证](operations/deployment.md#开发验证)。
