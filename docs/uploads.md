# 上传文件

把角色设定、参考图或工程素材拖进输入框，或者点回形针选择文件。文件卡片上能看到名称、大小和上传进度。可以移除、重试，也可以只发送附件。打开右上角文件夹可以下载原件或确认删除。在项目文件面板里打开 `user_upload/`，可直接添加供整个项目使用的素材。

例如，附上 `设定.docx` 并发送「请看看这份设定」，聊天记录会在这句话上方显示一张附件卡片，列出文件名、类型和大小。点击卡片即可下载原件。多个文件按发送顺序从上到下排列。只发文件时，消息里只显示附件卡片。[消息展示](../frontend/src/chat/chat-thread.tsx)

| 上传位置 | 谁能使用 | 保留时间 |
| --- | --- | --- |
| 普通聊天 | 当前聊天 | 删除文件或聊天时清理 |
| 项目聊天或项目文件面板 | 同一项目的所有聊天 | 删除文件或项目时清理，单独删除聊天会保留项目资料 |
| 输入框中已上传、还没发送的文件 | 当前账号的草稿 | 最多 24 小时，发送时归入目标目录 |

单文件最多 32 MiB，任何格式都可保存和下载。每个聊天或项目的上传区最多 256 MiB，每个账号也有 256 MiB 草稿空间。已启用 XFS 项目配额时，项目资料和其他工作文件共用 256 MiB 硬配额。同名文件自动编号，旧消息按文件 ID 引用原件。删除原件后旧卡片显示「文件已删除」，已引用的文字随聊天记录保留。

## 鸽酱怎样读取

例如，发送两份设定稿并问「分别引用两份文件中写角色动机的原话」。模型收到本轮的附件 ID、逻辑路径和大小。只要目录内有附件，就能用 `list_uploads` 查找文件，用 `read_upload(id, offset)` 分段读 UTF-8 文本。返回的 `next_offset` 是下一段的字节位置，最后一段返回 `null`。后续追问或上下文压缩后仍可回查原件。

启用沙箱后，前台命令和后台任务可以从 `/workspace/user_upload/` 读取原件，用镜像内已有工具处理二进制格式。处理结果可另存到工作目录。普通聊天的沙箱工作目录随命令沙箱回收，上传原件随聊天保留。[工具装配](../moegal_factory/harness/tools.py) · [挂载与验证](../sandbox_service/runtime.py)

## API 和验证

以下请求使用已登录账号的会话 Cookie，上传请求体为原始字节。重复同一次上传可复用 UUID 格式的 `Idempotency-Key` 请求头，服务端核对文件内容并返回原来的 ID。`name` 需要 URL 编码，`size` 是原始文件的字节数。

1. `POST /uploads/drafts?name=brief.md&size=5`，正文为 `hello`，响应含 `id`、`name`、`size`。放弃草稿可调用 `DELETE /uploads/drafts/{id}`。
2. 在现有的 `PUT /sessions/{id}/turns/{turn_id}` 或 `POST /chat` 请求中加入 `"attachment_ids": ["返回的 UUID"]`。如是首次通过 PUT 发消息，仍需传 `"create_session": true`。至少有一个附件时可省略文字。同一轮重发需保持附件 ID 和顺序一致。
3. 在 `/sessions/{id}/uploads` 或 `/workspaces/{id}/uploads` 使用 GET 列表或 POST 直接上传。路径后加 `/{文件 ID}` 可 GET 下载或 DELETE 删除。项目聊天的会话入口返回其项目的上传区。

文件网关保存字节，PostgreSQL 保存归属与引用。消息入队与草稿绑定一起提交，未完成的文件发布和删除会在恢复后重试。[接口](../moegal_factory/workspaces/upload_routes.py) · [绑定与恢复](../moegal_factory/workspaces/uploads.py)

验证普通聊天时，先发一条文字并等到回复，再上传一份正文含校验码的 Word 文档，提问「请读取文档并回复校验码」。看到正确的校验码，就验证了从草稿到会话、再到沙箱读取原件的整条路径。如果页面提示「暂时无法确认消息是否送达」，点提示旁的「重试」会沿用这条消息和附件的 ID。[消息重试](../frontend/src/chat/submissions.ts)

验证项目清理时，可在临时项目上传 `brief.md`，让沙箱执行 `cat /workspace/user_upload/brief.md`，再删除项目。文件网关会一起清理项目目录、沙箱留下的空挂载点和上传原件。[项目删除实现](../filesystem_service/app.py) · [执行节点验收用例](../sandbox_service/smoke.py)

运行 `uv run --locked python -m unittest tests.test_uploads` 验证归属、配额、分段读取、排队和恢复。浏览器回归见[上传测试](../frontend/tests/uploads.spec.ts)，真实执行节点的验证见 [Sandbox 运维说明](../sandbox_service/README.md)。
