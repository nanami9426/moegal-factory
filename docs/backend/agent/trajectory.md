# 对话轨迹采集与读取接口

[Agent](README.md) · [网页轨迹面板](../../frontend/trajectory.md)

排查一次导出失败时，轨迹把模型调用、工具执行、后台任务和压缩事件按会话、轮次、尝试次数关联起来。工具调用 ID 可用于把模型发出的工具请求和实际返回值配对。

## 事件来源与保存

- 来源为「上游」的模型调用带有 `protocol`。OpenAI 的 `responses` 记录 `/responses` 请求，其他供应商的 `chat_completions` 记录 `/chat/completions` 请求。两者都保存有序工具声明的 `tool_schema_hash`、实际响应和已收到的流式事件。来源为「SDK」时，只有适配器调用前的记录可用，发送前被拒绝的请求可能只有错误摘要。[请求与响应采集](../../../moegal_factory/harness/trajectory.py)
- Responses 按 `input` 中的 `function_call.call_id` 和 `function_call_output.call_id` 关联工具。图片位置 `message` 对应原始 `input` 下标，`part` 对应用户消息的 `content` 或工具结果的 `output` 下标。下载请求时保留原始结构，去除密钥和加密推理内容。[请求示例](context.md#openai-的工具续答)
- Harness 在上游 HTTP 请求中逐个记录图片块的位置、格式、尺寸、长度和 SHA-256，并将有序指纹与 SDK 展开的图片来源核对。列表和 SSE 只返回摘要。详情能按当时的顺序查看图片；下载请求 JSON 时，服务用当时发出的字节还原 Data URL，并沿用轨迹的凭证脱敏规则。仅有 SDK 记录或旧版图片摘要时，页面会标出可用的信息。
- 业务库在同一会话内按指纹保存一份图片字节，分别登记每个来源 ID。删除附件时，与该附件关联的预览和完整请求导出在同一个数据库事务中撤销，覆盖引用它的所有项目会话。相同内容的其他附件可以继续查看。最后一个来源撤销时清除对应字节，删除会话会清除它的全部轨迹图片。
- 压缩事件包含触发方式、前后用量估算及摘要，保存状态说明检查点是否已提交。[上下文与检查点](context.md#保存恢复与用量)
- 有图片引用的模型调用在详情中提供 `body.image_budget`。其中 `sent_count`、`sent_bytes` 是选用的张数与标准化后的字节数，`sent` 列出来源。`items` 列出文字占位的来源、轮次和工具调用 ID，`state` 区分卸载、未送达、删除或不可读取、模型不支持视觉。`new_count` 统计本次新增限制，`reasons` 中的 `count`、`bytes`、`provider` 分别表示数量、体积和上游图片限制。新卸载被采用时，该模型事件的 `checkpoint` 记录 `pending`、`saved` 或 `discarded`。实际发出的图片仍以 `image_count` 和 `body.wire_images` 为准，预算记录不会进入导出的请求 JSON。[选图规则](context.md#分批卸载与重读) · [双协议验证](../../../tests/test_image_context.py)
- [MCP 工具](mcp.md)按模型看到的名称记录，例如 `mcp_demo__work`。后台工具的提交回执带有任务编号，轨迹将它记为 `job`。排查时从工具事件打开[后台任务](tasks.md)，核对最终状态和输出文件。工具事件显示提交成功时，任务仍可能在排队。普通前台工具返回的业务字段 `id` 不会触发任务关联。[工具调用采集](../../../moegal_factory/harness/trajectory.py)
- 轨迹自启用采集起随会话存入业务库。Harness 在读取和订阅前校验登录账号拥有该会话。[轨迹存储](../../../moegal_factory/chat/trajectory.py) · [读取与订阅接口](../../../moegal_factory/chat/routes.py)

| 接口 | 用途 |
| --- | --- |
| `GET /sessions/{id}/trajectory` | 分页读取事件列表。 |
| `GET /sessions/{id}/trajectory/{event_id}` | 读取指定详情，包括可用的请求、响应和已收到的片段。 |
| `GET /sessions/{id}/trajectory/{event_id}/images/{slot}` | 按这次请求中的图片位置（从 0 开始）读取实际发送的字节。图片删除后返回 404。 |
| `GET /sessions/{id}/trajectory/{event_id}/request.json` | 下载该次上游请求的 JSON，包括完整图片编码。没有完整可导出的记录时返回 409，详情中的摘要仍可用。 |
| `GET /sessions/{id}/trajectory/events` | SSE 增量订阅，重连时通过 `Last-Event-ID` 续传。 |

## 模型请求失败时记录什么

失败的模型事件在列表和 SSE 中带有 `reason`（错误类型、上游错误码、HTTP 状态和可用的简短错误消息），`http_status` 表示实际 HTTP 响应状态。详情中的 `body.error` 保留错误信息，`body.wire_response` 保留上游 HTTP 错误 JSON 或短非 JSON 正文，已接收的 SSE 事件保存在 `body.chunks` 中。超过 4096 字符的非 JSON 错误正文只标记为未记录。

如果 Responses 在 HTTP 200 的流里发送 `response.failed`，轨迹会从 `response.error` 补齐 SDK 遗漏的错误消息。若 SDK 在发出请求前拒绝了参数，轨迹会记录安全的原因提示，不直接保存异常字符串。流中断时由[流式入口](../../../moegal_factory/harness/run.py)补全失败原因，保留已收到的片段。错误记录和摘要沿用轨迹凭证脱敏规则。

例如，上游返回 HTTP 429 和 `{"error":{"code":"insufficient_quota","message":"余额不足"}}`，该次调用标为 `failed`，`reason` 包含 `status_code: 429`、`code: "insufficient_quota"` 和 `message: "余额不足"`。若上游在 HTTP 200 的流里发送同样的错误，`http_status` 仍为 200，`reason.status_code` 则是 SDK 根据错误码识别的 429。两种情况均保留上述返回证据，明确的欠费或额度耗尽不会自动重试。

[错误与响应采集](../../../moegal_factory/harness/trajectory.py) · [轨迹存储与脱敏](../../../moegal_factory/chat/trajectory.py) · [执行策略](../../../moegal_factory/harness/policy.py)

运行 `uv run --locked python -m unittest tests.test_trajectory tests.test_responses` 验证两种协议的工具关联、流式失败和图片导出。[轨迹测试](../../../tests/test_trajectory.py) · [Responses 测试](../../../tests/test_responses.py) · [测试环境](../../operations/deployment.md#开发验证)

例如，一轮回复先调用 `read_image`，随后模型回答问题。第一个模型事件的 `image_count` 可以是 0，`executions` 指向工具事件。工具的 `requested_by` 对应发起调用的模型事件，`consumed_by` 对应首次携带结果的模型请求。后者的 `body.wire_images[0]` 记录图片所在的消息和内容块下标，`source_id` 和 `call_id` 分别标识附件或快照以及读取它的工具调用。来自用户消息的图片没有工具调用 ID。旧记录可在详情的 `body.links` 中按已保存的调用证据关联，图片字节无法追溯补录。
