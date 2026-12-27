# 普通聊天与项目工作区

[后端](../README.md) · [网页项目面板](../../frontend/projects.md) · [上传原件](uploads.md)

让鸽酱保存 `角色/主角.md`，可以直接在文件面板里打开。普通聊天按账号、会话和执行环境分别保存文件。同一项目的所有聊天共享项目目录，位置在项目创建时确定。处理结果可以直接放在工作区根目录或自己选择的子目录。

## 本机与云端工作区

[工作区管理器](../../../moegal_factory/workspaces/store.py)用 `Workspaces.open` 读取项目创建时保存的位置，用 `Workspaces.session_files` 绑定普通聊天所在的位置。两种工作区都由 [WorkspaceFiles](../../../moegal_factory/workspaces/client.py) 提供文件操作。本机通过 [ASGI 适配器](../../../moegal_factory/workspaces/local.py)在 Harness 进程内调用文件服务，云端通过带服务令牌的 HTTP 客户端访问网关。

| 场景 | 工作目录 | 上传原件 |
| --- | --- | --- |
| Windows 项目 | `.local/local-workspaces/projects/<账号 ID>/<项目 ID>/` | 工作目录下的 `user_upload/` |
| Windows 普通聊天 | `.local/local-workspaces/sessions/<账号 ID>/<会话 ID>/` | 工作目录下的 `user_upload/` |
| 云端项目 | 网关根目录下的 `<账号 ID>/<项目 ID>/`，挂到沙箱的 `/workspace` | [独立上传区](uploads.md)只读挂到 `/workspace/user_upload/` |
| 云端普通聊天 | 网关根目录下的 `.sessions/<账号 ID>/<会话 ID>/`，挂到沙箱的 `/workspace` | [独立上传区](uploads.md)只读挂到 `/workspace/user_upload/` |

Windows 的目录根路径可通过 `native.workspace_root` 修改。[本机命令](../../../moegal_factory/jobs/windows.py)和[文件接口](../../../filesystem_service/local.py)使用相同的路径规则。文件工具禁止改写上传原件，未隔离的 PowerShell 进程仍能修改文件。普通聊天和项目的文件面板按所属实例访问目录，后台任务使用同一位置。每个实例独立执行恢复和清理。

**验证**　创建本机项目，在文件面板的 `user_upload/` 中上传 `模型.glb`，请 Agent 执行 `Copy-Item -LiteralPath 'user_upload/模型.glb' -Destination '副本.glb'`。刷新面板后应能看到副本。切换默认环境后在同项目新开聊天，仍可读取它。另一云端项目不会出现该文件。参见[真实 PowerShell 测试](../../../tests/test_execution_environment.py)、[上传分流测试](../../../tests/test_location_uploads.py)和[旧数据升级测试](../../../tests/test_workspace_migration.py)。

## 面板和 Agent 如何访问同一文件

[工作区文件接口](../../../moegal_factory/workspaces/file_routes.py)使用 [Sessions.workspace_for_session](../../../moegal_factory/chat/service.py) 校验账号、项目绑定和环境。普通聊天打开空目录时返回空列表，写入文件或执行命令时才需要建立工作目录。项目聊天也可以按会话 ID 打开共享目录。

| 文件 | 网页文件面板 | Agent 文件工具 |
| --- | --- | --- |
| 常规文件 | 浏览、预览、下载、添加文件、新建目录、改名、移动、复制、删除 | 查询信息、分段读取字节、按版本读写文本、管理普通文件和目录 |
| 根目录下的 `user_upload/` | 通过[附件接口](uploads.md)上传、预览、下载和删除原件，也可复制到普通目录 | 原件只读，可按附件 ID 复制到普通目录。项目还可以按路径读取原件文本 |
| 根目录下的 `memory/` | 仅项目可见，能预览和下载 | 项目可按版本读写和删除记忆文本。普通聊天没有[项目记忆](../agent/memory.md) |

[前后台命令](../sandbox/README.md#工作目录与租约)与面板使用同一工作目录。云端原件在容器内只读。前台命令占用目录时，同轮 Agent 的文件工具[自动在当前沙箱中操作](../sandbox/README.md#命令之后继续用文件工具)。文件面板和其他聊天通过网关访问时可能返回 409，待本轮释放目录后再刷新。

**验证云端普通聊天**　让 Agent 执行 `printf 'ok' > check.txt`，下一轮用 `read_file` 读取。刷新页面或重启 Harness 后仍应能预览 `ok`。换一段普通聊天应找不到该文件。参见[跨重启与切换测试](../../../tests/test_workspaces.py)、[文件网关测试](../../../tests/test_session_filesystem.py)和[沙箱挂载测试](../../../tests/test_session_sandbox.py)。

## 文件信息与大文件下载

登录后，普通聊天用 `/sessions/{会话 ID}`，项目用 `/workspaces/{项目 ID}` 作为接口前缀。以下路径接在前缀之后。普通聊天可加 `execution_environment=sandbox` 或 `windows` 核对页面显示的位置，位置与实例不一致时返回 409。

| 请求 | 结果 |
| --- | --- |
| `GET /files?path=角色&details=true` | 每项含相对路径、类型、大小、修改时间、用途、版本和权限。省略 `details` 时只返回名称和类型。 |
| `GET /file-info?path=角色/head.glb` | 单项信息。列目录和查询信息只读文件状态，不扫描模型内容。 |
| `HEAD /download?path=角色/head.glb` | 查看文件大小、ETag 和可用的分段方式。 |
| `GET /download?path=角色/head.glb` | 下载原始字节。带 `Range: bytes=0-11` 时仅返回 GLB 的 12 字节文件头。 |
| `GET /image?path=贴图/face.png` | 复用[附件图片校验和缩放](../../../filesystem_service/images.py)，最长边 2048 像素。 |

[任务输出](../agent/tasks.md#统一任务结果与项目产物)的预览和下载会在 `/image` 或 `/download` 上附加 `version` 参数。用 `/file-info` 返回的版本下载后，修改文件，再用原版本请求，接口返回 409。即使文件在面板核对版本后被替换，[文件客户端](../../../moegal_factory/workspaces/client.py)也会检查实际打开的文件响应头。未指定版本时读取当前文件。

[下载链路](../../../moegal_factory/workspaces/transfer.py)按 64 KiB 分块。云端从 [Filesystem](../../../filesystem_service/binary.py) 转发响应，本机直接读已经打开并校验的句柄。浏览器关闭连接会释放资源。续传时同时发送 `Range` 和上次取得的 `If-Range` 版本。有效范围返回 206，版本变化时返回 200 并从头传输，越界或多个区间返回 416。上传原件的[附件下载接口](uploads.md)也支持这些请求头。

[预览组件](../../../frontend/src/workspaces/file-preview.tsx)与聊天附件共用。文本最多展示前 1 MiB，PDF 和 Office 等预览在浏览器内完成。带 `preview=true` 的请求每次最多传输 32 MiB，完整下载没有这个限制。GLB、BLEND 等文件可直接下载，浏览目录时不会预先下载模型。

Agent 可以用 `file_info` 查看元数据，用 `read_binary(path="角色/head.glb", offset=0, length=12)` 查看十六进制文件头。单次最多 4096 字节。实际处理高模时，将工作区相对路径交给本机程序或沙箱命令。

## 文件和目录操作

`POST /files?path=角色/head.glb&size=文件字节数` 直接写入普通目录。请求体为原始字节。父目录须已存在。Windows 本机上传不设固定大小上限，云端上传单文件最多 32 MiB，并受工作区配额限制。校验实际长度后才发布目标，同名文件不会被覆盖。

网页通过 `POST /file-operations` 操作文件，Agent 调用 `manage_file`。以下示例每次提交一行，路径都从当前工作区根目录开始。

```jsonl
{"action":"mkdir","path":"角色"}
{"action":"copy","path":"user_upload/head.glb","upload_id":"原件的附件 ID","destination":"角色/head.glb"}
{"action":"rename","path":"角色/head.glb","destination":"角色/source.glb","expected_version":"源文件的管理版本"}
{"action":"move","path":"角色/source.glb","destination":"source.glb","expected_version":"重新查询的管理版本"}
{"action":"delete","path":"角色","expected_version":"目录的管理版本"}
```

- 跨目录移动时给出完整目标路径。改名只能在同一父目录内进行。目录不能移入或复制到自己内部。
- 上传原件复制前会核对 ID、工作区、执行环境和实际文件名。复制后的文件独立保存。普通文件操作不能写入 `user_upload/` 或 `memory/`。
- 删除非空目录还需显式传 `recursive: true`。删除不可撤销。云端还有后台任务挂载时，目录管理会返回 409。若只有当前前台沙箱挂载，同轮 Agent 可以继续管理文件，面板仍需等本轮结束。
- 面板和 Agent 改名、移动、删除时使用 `file_info` 的管理版本。它取自文件标识、大小和时间，方便检查大文件变化。云端版本忽略挂载时变化的设备号，因此同一文件在网关和沙箱中的管理版本一致。升级前保存的云端管理版本需重新查询，旧 `If-Range` 可能触发从头下载。文本编辑仍使用 `read_file` 返回的正文版本。

[文件操作实现](../../../filesystem_service/operations.py) · [大文件测试](../../../tests/test_workspace_binary.py) · [复制和删除测试](../../../tests/test_workspace_operations.py) · [账号与双端联调](../../../tests/test_file_management.py)

## 两个聊天同时修改怎么办

新建文件时，Agent 可以用以下参数调用 `write_file`，成功后拿到实际的 `path` 和 `version`。

```json
{"path": "角色/主角.md", "content": "主角是一位动作设计师。", "expected_version": null}
```

读取 `read_file("角色/主角.md")` 会得到正文和版本。网关以文件字节的 SHA-256 作为版本。修改时 `expected_version` 须传入读取到的值，并提交完整新正文。若另一个聊天已先保存，网关返回 409。此时重新读取、核对两边的改动，再用新版本写入。创建时传 `null` 遇到已有同名文件也会得到冲突。

工具使用工作区相对路径，目录用 `/` 分隔，根目录用空字符串。文本读写上限为 256 KiB，编码为 UTF-8。网关和前台容器使用相同的[文本读写逻辑](../../../filesystem_service/disk.py)，核对版本后用临时文件原子替换目标。启用云端沙箱后，前台命令会持有独占租约，期间面板可能提示工作区正在使用。[网关读写实现](../../../filesystem_service/files.py) · [命令执行和项目卷](../sandbox/README.md#工作目录与租约)

项目记忆的删除也在锁内核对文本版本。Agent 的 `delete_memory_file` 经服务内部 `DELETE /workspaces/{owner}/{project}/memory-file` 接口删除 `memory/` 下单个文本文件，用户可以预览和下载记忆文件，不能通过工作区管理接口修改或删除它。[项目记忆](../agent/memory.md)

## 会话绑定与项目删除

| 操作 | 接口和语义 |
| --- | --- |
| 创建或列出 | `POST /workspaces` 接收 `{"name":"角色制作","execution_environment":"windows"}`。在云端实例传 `"sandbox"` 创建云端项目，省略位置时采用该实例的固定位置。重试使用相同的 `Idempotency-Key`，显式修改位置会返回 409。`GET /workspaces` 列出当前账号的项目及各自位置。 |
| 绑定聊天 | `POST /chat` 和首轮 `PUT /sessions/{id}/turns/{turn_id}` 接受 `workspace_id`。后续轮次恢复已绑定的项目，显式指定其他项目返回 409。会话摘要和详情都会返回该字段，普通聊天的值为 `null`。 |
| 按聊天浏览 | `GET /sessions/{id}/files?path=角色` 列目录，`GET /sessions/{id}/file?path=角色/主角.md` 预览文本。可附带 `execution_environment=windows` 或 `sandbox` 校验页面显示的位置。若位置已变，返回 409。 |
| 删除聊天 | `DELETE /sessions/{id}` 仅清理所属实例上该普通聊天的文件和原件。删除一段项目聊天保留项目目录、原件和记忆。 |
| 按项目浏览 | `GET /workspaces/{id}/files?path=角色` 列出直接子项，省略路径时打开项目根目录。`GET /workspaces/{id}/file?path=角色/主角.md` 返回 `path`、`content` 和 `version`。 |
| 移除项目 | `DELETE /workspaces/{id}` 成功返回 204，永久清理项目、其聊天和工作区文件，停止相关生成任务。单独删除一段聊天时，项目文件保留。 |

项目所有者、会话绑定和待完成的创建或删除状态保存在 PostgreSQL。上传、命令或文件工具用过的普通聊天位置都登记在 `moegal_session_upload_dirs`。删除时转入 `moegal_upload_cleanup`，即使没有上传过附件也能回收目录。若云端文件网关暂时离线或卷仍被占用，本机项目的清理不受影响。跨服务的操作中断后，Harness 会在服务恢复可用时重试。[项目恢复流程](../../../moegal_factory/app.py) · [工作区后端测试](../../../tests/test_workspaces.py)

工作区配置、备份、迁移和独立网关的读写验收见 [Filesystem 运维说明](../../../filesystem_service/README.md)。

启用云端共享卷时，每个普通聊天和每个项目各有独立的 XFS 硬配额，使用节点的 `project_mib` 和 `project_inodes` 配置。项目原件与项目目录共用这份配额，普通聊天原件按[上传限制](uploads.md)单独计量。[资源配置](../../../sandbox_service/README.md#调整节点资源)。
