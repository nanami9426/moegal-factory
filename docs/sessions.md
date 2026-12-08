# 账号、模型与聊天会话

[项目 Wiki](README.md)

聊天框支持拖入文件和只发附件。普通聊天的文件随当前聊天保留，项目聊天的资料在项目内共享。见[上传文件与 API 示例](uploads.md)。

关掉网页再打开，已提交的提问、正在输出的回复和队列都能从服务端的会话快照恢复。草稿和还在等待回执的提交保存在各自的浏览器标签页。[端到端链路](architecture.md#从点击发送到收到回复)

## 登录与会话归属

首次打开网页时选择「创建账号」，输入用户名和至少 8 个字符的密码。注册成功后直接进入聊天，侧栏底部可以退出。登录默认七天有效。API 客户端向 `POST /auth/register` 或 `POST /auth/login` 发送 `{"username":"用户名","password":"密码"}`，成功后获得用户 ID 和用户名，后续请求带上返回的 Cookie。`GET /auth/me` 查询当前用户，`POST /auth/logout` 撤销这次登录。模型、会话和项目接口都校验登录身份。[认证路由](../moegal_factory/auth/routes.py) · [登录会话存储](../moegal_factory/auth/store.py) · [认证测试](../tests/test_auth.py)

普通对话从 `/` 开始，首轮发送后地址为 `/c/{聊天ID}`。项目对话对应 `/g/{项目ID}` 和 `/g/{项目ID}/c/{聊天ID}`。复制链接可在另一个标签页打开。若链接中的项目写错，有该聊天访问权限的用户可以在 404 页面找到正确地址。[前端路由](../frontend/src/main.tsx) · [路由测试](../frontend/tests/routes.spec.ts)

## 发送、保存与模型选择

- 网页首轮使用客户端生成的会话和轮次 UUID，调用 `PUT /sessions/{id}/turns/{turn_id}`，传入 `message`、`create_session: true` 以及可选的 `model`、`workspace_id`。提交落库后返回 202 和会话详情。重发相同请求沿用两个 ID。明确重试失败轮次时，将 `attempt` 从上次值加一，初次为 1。
- 同步客户端使用 `POST /chat`，首轮发送 `{"message":"你好"}`，响应含 `session_id` 和 `reply`。后续请求带上 `session_id`，可指定 `model`。`GET /models` 列出可选模型和默认模型。
- 首条提问出现在侧栏时，临时标题取提问开头最多 24 个字符。首轮成功回复后，默认 Flash 模型按问答生成中文标题并推送到页面。命名失败时保留临时标题。`GET /sessions` 按最近活动列出会话，含标题和标题生成状态。

系统指令开头标明模型显示名，缺省时用模型 ID。上次成功回复使用 A 时，在界面选 B 会预览切换提示，改选 C 会更新为 A 到 C，切回 A 时提示消失。提交后界面把提示放在提问上方，后端在用户提问之后向模型提供独立的切换记录。排队消息保留发送时的选择，等开始处理时再与上一次成功回复用户的模型比较。历史轮次显示各自使用的模型。[模型身份和切换逻辑](../moegal_factory/models/context.py) · [模型测试](../tests/test_models.py)

## 流式回复与恢复

`GET /sessions/{id}/events` 首先推送 `snapshot`，随后 `thinking_delta` 与 `delta` 分别携带 `turn_id` 和新增的思考或正文 `text`。开始思考的快照含 `thinking_started_at`，完成、失败和标题更新也会产生快照。刷新或切换页面时后端继续生成，重新打开会先恢复已生成部分，再接收后续增量。服务进程重启导致生成中断时，已保存的提问可以在原处重新生成。

页面逐段显示思考和耗时，正文开始时默认收起思考区，用户手动展开后，本轮会保留所选状态。长代码块会跟随输出，在代码块内向上翻阅会暂停跟随，滚回底部后恢复。提问、回答和代码块可分别复制，复制回答保留 Markdown 并排除单独展示的思考。流式输出中也能复制已显示的内容。[消息展示](../frontend/src/chat/chat-thread.tsx) · [浏览器流式用例](../frontend/tests/streaming.spec.ts)

`GET /sessions/{id}` 返回按时间排列的 `turns`、`queued_messages`、`last_reply_model` 和最近一次成功回复的 `context_usage`。轮次里有提问、思考、正文、模型、尝试次数及 `streaming`、`completed` 或 `failed` 状态，模型切换时含 `switched_from`。上下文圆环的读数见[上下文管理](context.md)。[会话字段](../moegal_factory/chat/schemas.py) · [历史组装](../moegal_factory/chat/history.py)

## 排队、中止与删除

| 操作 | 页面行为与接口 |
| --- | --- |
| 回复期间继续提问 | 输入按提交顺序出现在队列中。当前回复或自动任务更新结束后，Harness 取队首，关闭页面后也会继续。只有后台命令运行时，可直接提问。 |
| 撤销或删除待发消息 | 「撤销」将指定消息放回输入框并覆盖草稿，「删除」取消该条。`DELETE /sessions/{id}/queued-messages/{turn_id}` 成功或重复取消返回 204，已开始执行返回 409。 |
| 中止当前工作 | 有工作时清空输入框，点击方形中止按钮并确认。Harness 停止确认时的回复、前台命令和后台任务，清空待发消息，保留已有输出。实际中止后，下次提问会带上中止通知。 |
| 查询中止结果 | `PUT /sessions/{id}/stops/{operation_id}` 每次确认生成一个 UUID，重试沿用同一个。回执和快照 `last_stop` 中的 `stopping` 表示等待确认，`stopped` 表示确实中止了工作，`finished` 表示工作已自然结束，`queue_cleared` 表示只清除了队列。 |
| 删除会话 | 在侧栏「⋯」中确认删除。`DELETE /sessions/{id}` 清理聊天并取消进行中及排队的生成、标题和相关任务，重复删除返回 204。其他标签页收到 `deleted`。之后读取详情返回 404，重发该会话的轮次返回 410。项目文件的生命周期见[项目与文件](workspaces.md)。 |

[会话服务](../moegal_factory/chat/service.py) · [中止协调](../moegal_factory/chat/stops.py) · [聊天 API 测试](../tests/test_chat.py) · [浏览器中止测试](../frontend/tests/stop-chat.spec.ts)
