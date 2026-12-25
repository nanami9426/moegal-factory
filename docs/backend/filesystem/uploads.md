# 上传接口、原件与归属

[文件系统](README.md) · [网页上传操作](../../frontend/uploads.md) · [沙箱只读挂载](../sandbox/README.md#工作目录与租约)

输入框先把原件暂存为账号草稿，发送时 Harness 再按会话绑定把它归入普通聊天或项目。直接向聊天或项目上传则归入指定上传区。每个原件在 PostgreSQL 的 `moegal_uploads` 中保存附件 ID、归属和 `execution_environment`。旧记录沿用云端位置。

项目使用创建时选定的位置，同项目的聊天和文件面板共用上传区。普通聊天按[账号偏好](../sessions.md#执行环境偏好)选择位置。Windows 的草稿和原件都保存在本机，云端原件仍由 Filesystem 服务保管，切换环境不会复制文件。草稿和接收它的工作区位置不同，发送会返回 422，可切回原位置或重新上传。

| 上传位置 | 谁能使用 | 保留时间 |
| --- | --- | --- |
| 普通聊天 | 当前聊天，上传列表按环境分开 | 删除文件时清理对应原件，删除聊天时清理两端的会话目录 |
| 项目聊天或项目文件面板 | 同一项目的所有聊天 | 删除文件或项目时清理，单独删除聊天会保留项目资料 |
| 输入框中已上传、还没发送的文件 | 当前账号在该位置的草稿 | 最多 24 小时，发送时归入目标目录 |

删除图片附件也会撤销引用该 ID 的轨迹预览及完整模型请求导出。项目图片的撤销覆盖项目中的各个聊天。[轨迹图片的保存和读取](../agent/trajectory.md)

### 上传大小和可用空间

| 位置 | 单文件 | 每个账号的草稿区 | 每个普通聊天或项目的上传区 |
| --- | --- | --- | --- |
| 本机 Windows | 应用不设上限 | 应用不设配额 | 应用不设配额 |
| 云端沙箱 | 32 MiB | 256 MiB | 256 MiB |

本机上传按数据流写入，实际能保存的大小取决于磁盘可用空间和文件系统。Harness 对本机上传和重试不设固定传输时限，仍校验声明长度和实际字节数。接收中的大文件不会因传输超过一小时被清理，草稿有效期从上传完成时开始计算。下载本机原件时，[本机文件接口](../../../moegal_factory/workspaces/local.py)按 64 KiB 分块读取。

云端启用 XFS 项目配额时，项目资料和其他工作文件还要共用[节点配置的项目空间](../../../sandbox_service/README.md#调整节点资源)，默认上限为 256 MiB。

两端分别处理同名文件。旧消息按文件 ID 引用原件。删除原件后旧消息仍保留附件引用和已引用的文字，网页可据此显示删除状态。

### 图片预览与模型输入

上传和图片解码分别处理。网关按文件头识别 JPEG、PNG、GIF、WebP 并校验解码，Harness 记录 `media_type`、`width`、`height`。图片预览和模型视觉输入仍要求原件不超过 32 MiB、总像素不超过 64 Mi 像素（约 6700 万）、单边不超过 32768 px。本机超出这些范围的原件按普通文件保留，命令可直接读取，网页不生成图片预览。损坏的图片记录 `image_error`。接受聊天消息时按照 `attachment_ids` 的顺序为有效图片分配 `image_index`。非视觉模型或超过 12 张时拒绝本次提交，不绑定草稿。

已登录账号可通过 `GET /uploads/drafts/{id}/preview` 和 `GET /sessions/{id}/uploads/{id}/preview`（项目也可用 `/workspaces/{id}/uploads/{id}/preview`）读取静态预览。默认最长边 320 px，`full=true` 时最长边 2048 px；预览不改写原件。所有读取仍核对账号和会话或项目归属。[图片校验和缩放](../../../filesystem_service/images.py) · [预览接口](../../../moegal_factory/workspaces/upload_routes.py)

## 上传与绑定示例

以下请求使用已登录账号的会话 Cookie，上传请求体为原始字节。重复同一次上传可复用 UUID 格式的 `Idempotency-Key` 请求头，服务端核对文件内容并返回原来的 ID。`name` 需要 URL 编码，`size` 是原始文件的字节数。

上传草稿或直接上传文件都可以附加查询参数 `execution_environment=windows` 或 `execution_environment=sandbox`，表示页面当前显示的目标位置。服务端仍按项目归属或账号偏好确定目录。若两者不符，服务端返回 409，不会把文件转交给另一端。

1. 普通聊天调用 `POST /uploads/drafts?name=brief.md&size=5`，项目聊天调用 `POST /uploads/drafts?workspace_id={项目 ID}&name=brief.md&size=5`。正文为 `hello`，响应含 `id`、`name`、`size` 以及 `execution_environment`（`windows` 或 `sandbox`）。同一上传请求在另一位置重试会返回 409。放弃草稿可调用 `DELETE /uploads/drafts/{id}`。
2. 在现有的 `PUT /sessions/{id}/turns/{turn_id}` 或 `POST /chat` 请求中加入 `"attachment_ids": ["返回的 UUID"]`。如是首次通过 PUT 发消息，仍需传 `"create_session": true`。至少有一个附件时可省略文字。同一轮重发需保持附件 ID 和顺序一致。
3. 在 `/sessions/{id}/uploads` 或 `/workspaces/{id}/uploads` 使用 GET 列表或 POST 直接上传。路径后加 `/{文件 ID}` 可 HEAD 查询、GET 下载或 DELETE 删除。下载支持[单段字节读取和续传](README.md#文件信息与大文件下载)。复制原件到普通目录时使用[文件操作接口](README.md#文件和目录操作)，需同时提供原件路径和附件 ID。项目聊天的会话入口返回其项目的上传区。

消息入队与草稿绑定一起提交。未完成的发布和删除会在原位置重试。切换普通聊天的执行环境后，旧消息仍可按原件 ID 预览、下载或删除，历史图片也可按 ID 取回。[接口](../../../moegal_factory/workspaces/upload_routes.py) · [绑定与恢复](../../../moegal_factory/workspaces/uploads.py) · [本机文件接口](../../../moegal_factory/workspaces/local.py)

## 按 ID 读取原件

发送两份设定稿并问「分别引用两份文件中写角色动机的原话」时，Agent 收到附件 ID、逻辑路径和大小。无论当前上传区是否有原件，`list_uploads` 都可调用，没有原件时返回空列表，`read_upload(id, offset)` 可分段读 UTF-8 文本。首次传 0，后续使用返回的字节位置 `next_offset`，末段返回 `null`。后续追问或上下文压缩后仍可凭 ID 读取原件。[工具装配](../../../moegal_factory/harness/tools.py) · [上下文管理](../agent/context.md)

`list_uploads` 和 `read_upload` 只读取本轮环境中的附件。对二进制模型，前后台命令可直接读取工作目录里的 `user_upload/`。Windows 上的原件保存在[本机工作目录](README.md#本机与云端工作区)内，本机命令和 stdio 工具没有沙箱隔离，请把结果写到其他文件，保留原件。云端沙箱把原件只读挂载到 `/workspace/user_upload/`。[沙箱挂载与校验](../../../sandbox_service/runtime.py)

已配置[工作区文件映射的 MCP 后台工具](../agent/mcp.md)可用附件 ID 处理本机大文件。例如，[测试服务](../../../tests/fixtures/mcp_server.py)的 `copy` 工具把输入参数映射到 `inputs`，Agent 传入 `{"inputs":[{"upload_id":"附件 ID"}],"output_directory":"模型","title":"模型处理报告"}`。执行前，Harness 按原账号、工作区和环境核对 ID，再把 `user_upload/原件.glb` 等相对路径、大小、类型和版本交给工具。原件已删除时，即使同名文件重新上传也会拒绝旧 ID。HTTP 服务不会自动获得本机目录或附件内容。[文件引用解析](../../../moegal_factory/workspaces/tasks.py)

## 验证

验证项目清理时，可在临时项目上传 `brief.md`，让沙箱执行 `cat /workspace/user_upload/brief.md`，再删除项目。文件网关会一起清理项目目录、沙箱留下的空挂载点和上传原件。[项目删除实现](../../../filesystem_service/app.py) · [执行节点验收用例](../../../sandbox_service/smoke.py)

在本机项目上传一份超过 32 MiB 的 `model.glb`，执行 PowerShell 命令 `Get-Item -LiteralPath .\user_upload\model.glb` 核对文件名和大小。切换账号偏好到云端，再打开这个项目检查原件仍在原处。将同一文件上传到云端项目时，服务端会返回 413。

在仓库根目录运行 `uv run --locked python -m unittest tests.test_uploads tests.test_location_uploads tests.test_mcp_assets` 验证归属、配额、分段读取、[跨环境恢复](../../../tests/test_location_uploads.py)和 [MCP 工具跨任务复用文件](../../../tests/test_mcp_assets.py)。测试库配置见[开发验证](../../operations/deployment.md#开发验证)，云端原件位置和备份见 [Filesystem 运维说明](../../../filesystem_service/README.md#上传原件与升级)。
