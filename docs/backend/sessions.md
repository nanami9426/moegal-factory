# 账号、会话 API 与事件流

[后端](README.md) · [网页聊天操作](../frontend/chat.md) · [从点击发送到收到回复](../architecture.md#从点击发送到收到回复)

Harness 以登录账号为边界管理会话。`Sessions` 保存提问，协调每个会话的回复、待发队列和中止操作，再向订阅方推送进度。[聊天路由](../../moegal_factory/chat/routes.py) · [会话服务](../../moegal_factory/chat/service.py)

## 登录与会话归属

向 `POST /auth/register` 或 `POST /auth/login` 发送 `{"username":"用户名","password":"示例密码12345678"}`。注册密码至少 8 个字符。成功后返回用户 ID 和用户名，后续请求携带返回的 Cookie。登录默认七天有效，`GET /auth/me` 查询当前用户，`POST /auth/logout` 撤销这次登录。模型、会话和项目接口都校验登录身份。[认证路由](../../moegal_factory/auth/routes.py) · [登录会话存储](../../moegal_factory/auth/store.py) · [认证测试](../../tests/test_auth.py)

## 执行环境偏好

登录后调用 `GET /auth/execution-environment` 查看当前选择和服务端可用的执行环境。新账号和从未设置过的账号默认选择云端沙箱。示例返回值如下。

```json
{"environment":"sandbox","windows_available":true,"sandbox_available":false}
```

向 `PUT /auth/execution-environment` 发送 `{"environment":"windows"}` 选择本机 Windows，或发送 `{"environment":"sandbox"}` 切回云端沙箱。成功后返回与查询相同的三个字段。所有登录账号都能保存任一选择，各自的设置互不影响。选择本机时，命令直接在 **运行 Harness 的 Windows 主机** 上执行，具有该进程的系统权限，没有沙箱隔离。

可用性与偏好分别返回。`windows_available` 表示本机能否调用 PowerShell，`sandbox_available` 表示 Harness 是否已配置沙箱客户端。即使对应环境暂不可用也能保存选择，服务端会保留该值，不自动改选其他环境。偏好保存在 PostgreSQL 表 `user_execution_preferences` 中，重新登录后仍生效。

账号偏好决定普通聊天的新提问和创建项目时的默认值。[项目聊天](filesystem/README.md#本机与云端工作区)使用项目的固定位置。提交提问后，`GET /sessions/{id}` 返回的 `turns[]` 和 `queued_messages[]` 中，`execution_environment` 记录该次提问选定的环境。继续回答会沿用原值。`executions[]` 和 `tasks[]` 的同名字段标明命令和后台任务的实际执行位置。例如，切换到云端后，原有 Windows 任务的 `execution_environment` 仍为 `"windows"`，该任务唤起的自动回复也保留这个值。[轮次与任务测试](../../tests/test_execution_environment.py)

运行 `uv run --locked python -m unittest tests.test_execution_preferences` 验证登录、同源写入、账号隔离及环境不可用时的选择。[账号接口](../../moegal_factory/auth/routes.py) · [偏好存储](../../moegal_factory/environment.py) · [测试用例](../../tests/test_execution_preferences.py)

## 模型显示偏好

登录、注册和 `GET /auth/me` 返回的 `hidden_model_ids` 是该账号取消勾选的模型 ID。新账号和没有偏好记录的旧账号返回空数组。Harness 启动时自动创建 PostgreSQL 表 `user_model_preferences`，每个账号最多一条记录。

例如，要只隐藏 DeepSeek 下的一个模型，向 `PUT /auth/model-visibility` 提交完整隐藏名单，ID 取自 `GET /models`。

```json
{"hidden_model_ids":["deepseek::deepseek-v4-pro"]}
```

成功后返回更新后的账号信息。隐藏所有可用模型会返回 422。传入 `{"hidden_model_ids":[]}` 会删除偏好记录，恢复默认显示。供应商离线时，网页保留这个供应商之前的隐藏项。偏好只影响网页选择框，`GET /models` 仍返回完整的可用目录，后端模型调用权限不变。

运行 `uv run --locked python -m unittest tests.test_models` 验证重新登录、账号隔离、目录刷新及恢复默认。[设置页面](../frontend/chat.md#设置模型显示) · [账号接口](../../moegal_factory/auth/routes.py) · [保存与读取](../../moegal_factory/auth/store.py) · [测试用例](../../tests/test_models.py)

## 模型思考强度

先读 `GET /models`。例如，某个模型的 `effort` 字段如下。

```json
{
  "supported_levels": ["low", "high", "max"],
  "default_level": "high",
  "can_disable": true
}
```

`supported_levels` 列出可选强度，`can_disable` 单独表示能否关闭，`default_level` 未知时为 `null`。目录优先采用上游声明，过滤未知档位。DeepSeek 的已知型号单独支持关闭思考。OpenAI 上游未声明档位时，Harness 按已核对的型号和带日期的快照查表。没有可靠信息的模型省略 `effort`。[目录解析](../../moegal_factory/models/catalog.py) · [档位与型号表](../../moegal_factory/models/capabilities.py)

**保存偏好**　向 `PUT /auth/model-effort` 提交一个模型的选择。成功时返回相同的两个字段。

```json
{"model":"deepseek::deepseek-flash","reasoning_effort":"max"}
```

传 `null` 清除该模型的偏好，传字符串 `"none"` 表示关闭思考。登录、注册和 `GET /auth/me` 返回按完整模型 ID 索引的 `model_efforts`，新账号为空对象。Harness 启动时自动创建 PostgreSQL 表 `user_model_efforts`，每个账号和模型组合只存一条选择。恢复模型显示设置不会清除思考强度。[账号接口](../../moegal_factory/auth/routes.py) · [偏好存储](../../moegal_factory/auth/store.py)

**提交聊天**　网页按偏好填入本次请求。直接调用 `POST /chat` 或 `PUT /sessions/{id}/turns/{turn_id}` 时，省略 `reasoning_effort` 或传 `null` 都让供应商决定强度，即使账号已保存偏好也一样。例如，同步请求可发送以下内容。

```json
{"message":"比较两种导出方案","model":"deepseek::deepseek-flash","reasoning_effort":"low"}
```

保存偏好和提交聊天都会[校验档位](../../moegal_factory/models/selection.py)。选择了模型不支持的档位时返回 HTTP 422 和 `detail.code = "effort_unavailable"`。显式选择保存在轮次和队列的 `model.reasoning_effort`。同一轮同一次提交重送时必须保持原值，手动增加 `attempt` 可换档。只调整强度不会产生 `switched_from`。

运行 `uv run --locked python -m unittest tests.test_effort tests.test_responses` 验证账号隔离、排队、重试和两种上游请求格式。[网页操作](../frontend/chat.md#选择思考强度) · [请求构造](agent/context.md#上游模型收到的消息) · [接口测试](../../tests/test_effort.py)

## 账号头像

注册、登录和 `GET /auth/me` 的响应包含 `avatar_version`。该字段为 `null` 时，网页使用[默认头像](../../frontend/public/avatars/default.svg)。每次上传成功都会生成新版本，方便网页立即切换图片。以下接口都只访问当前登录账号。

| 操作 | 请求和响应 |
| --- | --- |
| 上传 | `PUT /auth/avatar` 使用 `Content-Type: image/png`，请求体为裁剪好的 256 × 256 静态 PNG，最多 512 KiB。成功返回更新后的账号信息。 |
| 查看 | `GET /auth/avatar` 返回 PNG。可用 `?v=版本号` 指定当前版本。未设置头像或版本已过期时返回 404。 |
| 恢复默认 | `DELETE /auth/avatar` 删除自定义图片，返回 `avatar_version` 为 `null` 的账号信息。 |

Harness 启动时自动创建 PostgreSQL 表 `user_avatars`，每个账号只保留当前版本。服务端解码并重新编码图片，去除原有元数据。超出大小上限返回 413，媒体类型不符返回 415，图片损坏或尺寸不符返回 422，原头像保持不变。

运行 `uv run --locked python -m unittest tests.test_auth` 验证替换、重新登录、账号隔离及恢复默认。[认证路由](../../moegal_factory/auth/routes.py) · [图片校验](../../moegal_factory/auth/avatar.py) · [头像存储](../../moegal_factory/auth/store.py) · [网页裁剪](../frontend/chat.md#更换头像)

## 提交与选择模型

- **流式回复**　客户端生成会话和轮次 UUID。首轮调用 `PUT /sessions/{id}/turns/{turn_id}`，传入 `message`、`create_session: true` 以及可选的 `model`、`workspace_id`。提问保存后返回 202 和会话详情。同一提交重送时沿用两个 ID 和原参数。明确重试失败轮次时，将 `attempt` 从上次值加一，初次为 1。存在执行检查点时，恢复已确认的工具结果，允许继续调用新工具。[附件提交](filesystem/uploads.md#上传与绑定示例) · [项目绑定](filesystem/README.md#会话绑定与项目删除)
- **同步回复**　首轮向 `POST /chat` 发送 `{"message":"你好"}`，响应含 `session_id` 和 `reply`。后续请求带上 `session_id`，可指定 `model`；未指定时使用部署配置的默认模型。`GET /models` 列出上游可选模型和网页默认选择。排队消息保留提交时的选择。[Agent 的模型切换记录](agent/README.md#模型如何看到当前提问)
- **会话列表**　`GET /sessions` 按最近活动返回会话，包含标题和标题生成状态。临时标题取首条提问开头最多 24 个字符，首轮成功回复后由配置的默认模型按问答生成中文标题并推送。命名失败时保留临时标题。
- **普通聊天筛选**　列表、详情和改名回执的 `last_execution_environment` 表示最近一次已开始处理的用户提问的位置。排队中的提问和后台任务自动续答不改变归类，没有位置记录的旧轮次按 `sandbox` 处理。切换账号偏好后，先检查旧会话归类，再发一条新消息验证它随新轮次更新。[批量查询](../../moegal_factory/chat/store.py) · [执行环境测试](../../tests/test_execution_environment.py)

模型目录中的 `provider_id`、`provider_name` 用于[模型设置页](../frontend/chat.md#设置模型显示)的供应商分组。聊天页只显示模型短名称，同名模型用序号区分。所有模型都使用 `供应商ID::模型ID`；提交聊天时传目录返回的完整 `id`，不用自行拼接显示名称。部分目录获取失败时仍返回其他可用模型，并通过 `unavailable_providers` 提示失败的供应商。[多供应商配置](../operations/deployment.md#同时接入多个供应商)

## 重命名会话

向 `PATCH /sessions/{id}` 发送 `{"title":"角色动作导出"}`。标题去除首尾空白后应为 1 到 80 个字符的单行文本，允许重名。成功返回更新后的 `SessionSummary`，其中 `title_pending` 为 `false`。标题无效返回 422，会话不存在或属于其他账号返回 404。

[会话服务](../../moegal_factory/chat/service.py) 同时保存标题和元数据标记 `moegal_manual_title`，停止该会话的自动命名，并向活跃订阅推送快照。改名保留最近活动时间、历史消息和项目归属。可在首轮回复期间改名，等回复完成后通过 `GET /sessions/{id}` 核对手动标题。[权限与排序测试](../../tests/test_chat.py) · [流式与自动命名测试](../../tests/test_streaming.py)

## 详情与流式恢复

`GET /sessions/{id}` 返回按时间排列的 `turns`、`queued_messages`、`last_reply_model` 和最近一次成功回复的 `context_usage`。轮次含提问、思考、正文、模型、尝试次数及 `streaming`、`completed` 或 `failed` 状态。切换模型时含 `switched_from`。`resumable` 表示已接纳的轮次可继续，`waiting_for_tasks` 表示该回复主动让出执行轮次等待后台任务，`waiting_task_ids` 保存相应任务 ID。失败原因区分模型重试耗尽、循环和其他暂停。[会话字段](../../moegal_factory/chat/schemas.py) · [历史组装](../../moegal_factory/chat/history.py) · [上下文用量](agent/context.md#保存恢复与用量)

SDK 或上游拒绝模型请求参数时，网页轮次返回 `status: "failed"` 和 `error: "model_request_rejected"`，不自动重试。同步 `POST /chat` 返回 HTTP 422，`detail.code` 同为 `model_request_rejected`。明确欠费或额度耗尽的轮次仍返回 `upstream_quota_exceeded`。处理原因或更换模型后，沿用原轮次 ID 和递增的 `attempt` 继续。可在[对话轨迹](agent/trajectory.md)核对原因。[拒绝与恢复测试](../../tests/test_responses.py)

订阅 `GET /sessions/{id}/events` 首先收到 `snapshot`。随后 `thinking_delta` 和 `delta` 分别携带 `turn_id` 和新增的思考或正文 `text`。开始思考的快照含 `thinking_started_at`，完成、失败和标题更新也会产生快照。客户端重连后可从快照恢复已生成的部分。服务进程重启导致生成中断时，已保存的提问支持原处重试。[SSE 输出](../../moegal_factory/chat/events.py) · [流式测试](../../tests/test_streaming.py)

联网开始和结束时，快照中的 `turns[].web_cards` 会更新。`activity` 里 `kind` 为 `web` 的条目通过 `id` 关联卡片，`preamble` 保存卡片前的回复。搜索卡片包含关键词和来源短摘要，阅读卡片包含链接、已读取字符数和截断标记。调用 `POST /chat` 后也能从会话详情读取这些卡片。[联网工具](agent/web.md) · [历史组装](../../moegal_factory/chat/history.py)

## 排队、中止与删除

| 操作 | 接口与结果 |
| --- | --- |
| 回复期间继续提交 | 新提问排队。当前回复或自动任务更新结束后，Harness 取队首。仅有后台命令运行时可直接开始新提问。 |
| 取消待发消息 | `DELETE /sessions/{id}/queued-messages/{turn_id}` 成功或重复取消返回 204，消息已开始执行返回 409。 |
| 结束单个后台任务 | `DELETE /sessions/{id}/tasks/{job}` 返回任务快照。`cancel_requested: true` 表示等待确认。取消成功后，`ended_by` 区分用户手动结束（`user`）与 [Agent 结束](agent/tasks.md#取消单个后台任务)（`agent`）。旧字段 `ended_by_user` 只在用户手动结束时为真。 |
| 中止当前工作 | `PUT /sessions/{id}/stops/{operation_id}` 停止确认时的回复、前台命令和后台任务，清空待发队列，保留已有输出。每次确认使用新的 UUID，重试沿用原 ID。实际中止后，下次提问会带上中止通知。 |
| 确认中止结果 | 回执和快照的 `last_stop` 中，`stopping` 表示正在等待中止结果，`stopped` 表示确实中止了工作，`finished` 表示工作已自然结束，`queue_cleared` 表示只清除了队列。 |
| 删除会话 | `DELETE /sessions/{id}` 清理聊天并取消进行中及排队的生成、标题和相关任务，重复删除返回 204。其他订阅方收到 `deleted`。之后读取详情返回 404，重发该会话的轮次返回 410。普通聊天清理两端工作区，项目聊天保留项目文件。[工作区生命周期](filesystem/README.md#会话绑定与项目删除) |

[中止协调](../../moegal_factory/chat/stops.py) · [聊天 API 测试](../../tests/test_chat.py)
