# 上传接口、原件与归属

[文件系统](README.md) · [网页上传操作](../../frontend/uploads.md) · [沙箱只读挂载](../sandbox/README.md#工作目录与租约)

上传分两步。输入框先把原件暂存为账号草稿，发送时 Harness 再按会话绑定把它归入普通聊天或项目。直接向聊天或项目上传则归入指定上传区。网关保存文件字节，Harness 在 PostgreSQL 中记录归属和附件 ID。

| 上传位置 | 谁能使用 | 保留时间 |
| --- | --- | --- |
| 普通聊天 | 当前聊天 | 删除文件或聊天时清理 |
| 项目聊天或项目文件面板 | 同一项目的所有聊天 | 删除文件或项目时清理，单独删除聊天会保留项目资料 |
| 输入框中已上传、还没发送的文件 | 当前账号的草稿 | 最多 24 小时，发送时归入目标目录 |

删除图片附件也会撤销引用该 ID 的轨迹预览及完整模型请求导出。项目图片的撤销覆盖项目中的各个聊天。[轨迹图片的保存和读取](../agent/trajectory.md)

单文件最多 32 MiB，任何格式都可保存和下载。每个聊天或项目的上传区最多 256 MiB，每个账号也有 256 MiB 草稿空间。已启用 XFS 项目配额时，项目资料和其他工作文件共用 256 MiB 硬配额。同名文件自动编号，旧消息按文件 ID 引用原件。删除原件后旧消息仍保留附件引用和已引用的文字，网页可据此显示删除状态。

图片原件与其他文件共用这套机制。网关按字节识别 JPEG、PNG、GIF、WebP 并校验解码，Harness 记录 `media_type`、`width`、`height`。为避免异常压缩图片消耗过多内存，解码上限为 64 Mi 像素（约 6700 万），单边不超过 32768 px；损坏或超限的图片记录 `image_error`。接受聊天消息时按照 `attachment_ids` 的顺序为有效图片分配 `image_index`；非视觉模型或超过 12 张时拒绝本次提交，不绑定草稿。旧附件在再次绑定或读取时按实际内容识别。

已登录账号可通过 `GET /uploads/drafts/{id}/preview` 和 `GET /sessions/{id}/uploads/{id}/preview`（项目也可用 `/workspaces/{id}/uploads/{id}/preview`）读取静态预览。默认最长边 320 px，`full=true` 时最长边 2048 px；预览不改写原件。所有读取仍核对账号和会话或项目归属。[图片校验和缩放](../../../filesystem_service/images.py) · [预览接口](../../../moegal_factory/workspaces/upload_routes.py)

## 上传与绑定示例

以下请求使用已登录账号的会话 Cookie，上传请求体为原始字节。重复同一次上传可复用 UUID 格式的 `Idempotency-Key` 请求头，服务端核对文件内容并返回原来的 ID。`name` 需要 URL 编码，`size` 是原始文件的字节数。

1. `POST /uploads/drafts?name=brief.md&size=5`，正文为 `hello`，响应含 `id`、`name`、`size`。放弃草稿可调用 `DELETE /uploads/drafts/{id}`。
2. 在现有的 `PUT /sessions/{id}/turns/{turn_id}` 或 `POST /chat` 请求中加入 `"attachment_ids": ["返回的 UUID"]`。如是首次通过 PUT 发消息，仍需传 `"create_session": true`。至少有一个附件时可省略文字。同一轮重发需保持附件 ID 和顺序一致。
3. 在 `/sessions/{id}/uploads` 或 `/workspaces/{id}/uploads` 使用 GET 列表或 POST 直接上传。路径后加 `/{文件 ID}` 可 GET 下载或 DELETE 删除。项目聊天的会话入口返回其项目的上传区。

消息入队与草稿绑定一起提交，未完成的文件发布和删除会在恢复后重试。[接口](../../../moegal_factory/workspaces/upload_routes.py) · [绑定与恢复](../../../moegal_factory/workspaces/uploads.py)

## 按 ID 读取原件

发送两份设定稿并问「分别引用两份文件中写角色动机的原话」时，Agent 收到附件 ID、逻辑路径和大小。无论当前上传区是否有原件，`list_uploads` 都可调用，没有原件时返回空列表，`read_upload(id, offset)` 可分段读 UTF-8 文本。首次传 0，后续使用返回的字节位置 `next_offset`，末段返回 `null`。后续追问或上下文压缩后仍可凭 ID 读取原件。[工具装配](../../../moegal_factory/harness/tools.py) · [上下文管理](../agent/context.md)

启用 Sandbox 后，前台命令和后台任务还可从 `/workspace/user_upload/` 读取原件，用镜像内已有工具处理二进制格式，并将结果写到工作目录。[沙箱挂载与校验](../../../sandbox_service/runtime.py)

## 验证

验证项目清理时，可在临时项目上传 `brief.md`，让沙箱执行 `cat /workspace/user_upload/brief.md`，再删除项目。文件网关会一起清理项目目录、沙箱留下的空挂载点和上传原件。[项目删除实现](../../../filesystem_service/app.py) · [执行节点验收用例](../../../sandbox_service/smoke.py)

在仓库根目录运行 `uv run --locked python -m unittest tests.test_uploads` 验证归属、配额、分段读取、排队和恢复。测试库配置见[开发验证](../../operations/deployment.md#开发验证)，原件位置和备份见 [Filesystem 运维说明](../../../filesystem_service/README.md#上传原件与升级)。
