# 对话轨迹采集与读取接口

[Agent](README.md) · [网页轨迹面板](../../frontend/trajectory.md)

排查一次导出失败时，轨迹把模型调用、工具执行、后台任务和压缩事件按会话、轮次、尝试次数关联起来。工具调用 ID 可用于把模型发出的工具请求和实际返回值配对。

## 事件来源与保存

- 来源为「上游」的请求来自发往 `/chat/completions` 的 HTTP 请求，流中断时也可查看已收到的流式事件。来源为「SDK」时，记录的是适配器调用前的消息、工具和设置。上游模型事件还记录有序工具声明的 `tool_schema_hash`，可与缓存 token 用量对照。[请求与响应采集](../../../moegal_factory/harness/trajectory.py)
- 多模态请求中，图片标签及附件 ID 保留在相邻文本，实际 Base64 替换为格式、尺寸和体积等元数据。轨迹可以核对图号和图片是否进入上游请求，但不作为原件存储。
- 压缩事件包含触发方式、前后用量估算及摘要，保存状态说明检查点是否已提交。[上下文与检查点](context.md#保存恢复与用量)
- 轨迹自启用采集起随会话存入 PostgreSQL。Harness 在读取和订阅前校验登录账号拥有该会话。[轨迹存储](../../../moegal_factory/chat/trajectory.py) · [读取与订阅接口](../../../moegal_factory/chat/routes.py)

| 接口 | 用途 |
| --- | --- |
| `GET /sessions/{id}/trajectory` | 分页读取事件列表。 |
| `GET /sessions/{id}/trajectory/{event_id}` | 读取指定详情，包括可用的请求、响应和已收到的片段。 |
| `GET /sessions/{id}/trajectory/events` | SSE 增量订阅，重连时通过 `Last-Event-ID` 续传。 |

核对上游重试、工具调用关联或中断前已接收的片段，可运行 `uv run --locked python -m unittest tests.test_trajectory`。[轨迹测试](../../../tests/test_trajectory.py) · [测试环境](../../operations/deployment.md#开发验证)
