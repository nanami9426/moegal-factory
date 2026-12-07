# 系统架构与请求链路

[项目 Wiki](README.md)

用户在项目里发送「把角色设定保存到文件」时，浏览器负责提交和展示，Harness 负责选择模型、校验权限和执行工具，文件最终写入项目工作区。刷新页面后，浏览器可以从会话快照接回同一轮回复。

| 组件 | 职责与数据位置 |
| --- | --- |
| React WebUI | 展示登录、聊天、项目文件和任务面板。当前标签页保存草稿、待确认的提交，聊天记录从服务端恢复。[前端入口](../frontend/src/main.tsx) |
| Harness | FastAPI 组装登录和会话路由。`Sessions` 按会话协调回复、排队、中止、任务通知。`ChatRun` 为每轮装配 Pydantic AI、工具和上下文能力，通过 DeepSeek 生成回复。[应用装配](../moegal_factory/app.py) · [Agent 运行入口](../moegal_factory/harness/run.py) |
| PostgreSQL | 保存账号与登录会话、项目归属、原始聊天记录、任务状态及结果快照、上下文检查点和对话轨迹。[数据库初始化](../moegal_factory/database.py) · [聊天存储](../moegal_factory/chat/store.py) |
| Filesystem | 根据用户与项目定位外部工作区，处理目录、UTF-8 文本、版本校验和写入。网页文件面板与 Agent 文件工具使用同一网关。[项目文件流程](workspaces.md) |
| Sandbox | 可选的离线 Linux 命令执行服务。节点负责容器、排队、日志和回收。项目任务可访问项目卷，普通聊天使用临时空间。[前台与后台命令](tasks.md) |

## 从点击发送到收到回复

1. `ChatComposer` 将输入交给 `useChat.send`。前端把轮次 ID 和待发送内容记到当前标签页，调用 `PUT /sessions/{id}/turns/{turn_id}`。同一提交重送时沿用 ID，页面可将回执与本地提交匹配。[提交与匹配](../frontend/src/chat/submissions.ts) · [标签页恢复](../frontend/src/chat/tab-state.ts) · [聊天协调](../frontend/src/chat/use-chat.ts)
2. `Sessions.submit` 校验归属、保存提问并安排本会话的执行顺序。轮到它时，`ChatRun.stream` 使用该轮选定的模型。同步客户端可用 `POST /chat` 进入 `Sessions.reply`。当前部署由同一个 Harness worker 协调会话中的事件与任务。[聊天路由](../moegal_factory/chat/routes.py) · [会话服务](../moegal_factory/chat/service.py)
3. 每次模型请求前，Harness 装配可用工具、传递任务通知并按需压缩历史。模型要求写文件时，工具将请求发给 Filesystem，结果返回模型供下一步使用。工具执行与最终回复分别可在轨迹中查看。[工具启用条件](../moegal_factory/harness/tools.py) · [上下文管理](context.md) · [对话轨迹](trajectory.md)
4. WebUI 订阅 `GET /sessions/{id}/events`。连接和重连先收到会话快照，再按轮次合并思考和正文增量。服务端保存完成的回复并推送更新，浏览器据此恢复历史或继续显示当前输出。[历史组装](../moegal_factory/chat/history.py) · [SSE 输出](../moegal_factory/chat/events.py) · [订阅](../frontend/src/chat/use-session-stream.ts) · [消息展示](../frontend/src/chat/chat-thread.tsx)

## 开发入口

改模型身份或切换提示，从[模型上下文](../moegal_factory/models/context.py)和[每轮运行指令](../moegal_factory/harness/run.py)进入。改模型目录与默认选择，从[模型目录](../moegal_factory/models/catalog.py)进入。回复 Agent 和标题 Agent 在 [Agent 工厂](../moegal_factory/harness/agent.py)创建。其他功能按 [Wiki 索引](README.md)定位。

验证一次流式对话可参考[后端流式测试](../tests/test_streaming.py)和[浏览器流式测试](../frontend/tests/streaming.spec.ts)。测试环境见[部署与开发验证](deployment.md#开发验证)。
