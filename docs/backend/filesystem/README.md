# 普通聊天与项目工作区

[后端](../README.md) · [网页项目面板](../../frontend/projects.md) · [上传原件](uploads.md)

让鸽酱保存 `角色/主角.md`，可以直接在文件面板里打开。普通聊天按账号、会话和执行环境分别保存文件。同一项目的所有聊天共享项目目录，位置在项目创建时确定。处理结果可以直接放在工作区根目录或自己选择的子目录。

## 本机与云端工作区

[工作区管理器](../../../moegal_factory/workspaces/store.py)用 `Workspaces.open` 读取项目创建时保存的位置，用 `Workspaces.session_files` 绑定普通聊天所在的位置。两种工作区都由 [WorkspaceFiles](../../../moegal_factory/workspaces/client.py) 提供文件操作。本机通过 [ASGI 适配器](../../../moegal_factory/workspaces/local.py)在 Harness 进程内调用文件服务，云端通过带服务令牌的 HTTP 客户端访问网关。

| 场景 | 工作目录 | 上传原件 |
| --- | --- | --- |
| Windows 项目 | `.local/windows/projects/<账号 ID>/<项目 ID>/` | 工作目录下的 `user_upload/` |
| Windows 普通聊天 | `.local/windows/sessions/<账号 ID>/<会话 ID>/` | 工作目录下的 `user_upload/` |
| 云端项目 | 网关根目录下的 `<账号 ID>/<项目 ID>/`，挂到沙箱的 `/workspace` | [独立上传区](uploads.md)只读挂到 `/workspace/user_upload/` |
| 云端普通聊天 | 网关根目录下的 `.sessions/<账号 ID>/<会话 ID>/`，挂到沙箱的 `/workspace` | [独立上传区](uploads.md)只读挂到 `/workspace/user_upload/` |

Windows 的目录根路径可通过 `native.workspace_root` 修改。[本机命令](../../../moegal_factory/jobs/windows.py)和[文件接口](../../../filesystem_service/local.py)使用相同的路径规则。文件工具禁止改写上传原件，未隔离的 PowerShell 进程仍能修改文件。普通聊天的面板跟随当前账号偏好。切换环境后，两端各有自己的目录和上传列表，切回来可继续使用原来的文件。已提交的提问和后台任务沿用提交时的位置。

**验证**　创建本机项目，在文件面板上传 `模型.glb`，请 Agent 执行 `Copy-Item -LiteralPath 'user_upload/模型.glb' -Destination '副本.glb'`。刷新面板后应能看到副本。切换默认环境后在同项目新开聊天，仍可读取它。另一云端项目不会出现该文件。参见[真实 PowerShell 测试](../../../tests/test_execution_environment.py)、[上传分流测试](../../../tests/test_location_uploads.py)和[旧数据升级测试](../../../tests/test_workspace_migration.py)。

## 面板和 Agent 如何访问同一文件

[会话接口](../../../moegal_factory/chat/routes.py)使用 [Sessions.workspace_for_session](../../../moegal_factory/chat/service.py) 校验账号、项目绑定和环境。普通聊天打开空目录时返回空列表，写入文件或执行命令时才需要建立工作目录。项目聊天也可以按会话 ID 打开共享目录。

| 文件 | 网页文件面板 | Agent 文件工具 |
| --- | --- | --- |
| 常规文件 | 列目录、预览 UTF-8 文本 | 两种聊天都能列目录、读取文本和按版本写入 |
| 根目录下的 `user_upload/` | 通过[附件接口](uploads.md)上传、预览、下载和删除原件 | 只读。普通聊天走附件工具，项目还可以按路径读取原件文本 |
| 根目录下的 `memory/` | 仅项目可见，只读 | 项目可按版本读写和删除记忆文本。普通聊天没有[项目记忆](../agent/memory.md) |

[前后台命令](../sandbox/README.md#工作目录与租约)与面板使用同一工作目录。云端原件在容器内只读，前台命令占用目录时，文件面板和文件工具可能返回 409。待本轮释放目录后再刷新。

**验证云端普通聊天**　让 Agent 执行 `printf 'ok' > check.txt`，下一轮用 `read_file` 读取。刷新页面或重启 Harness 后仍应能预览 `ok`。换一段普通聊天应找不到该文件。参见[跨重启与切换测试](../../../tests/test_workspaces.py)、[文件网关测试](../../../tests/test_session_filesystem.py)和[沙箱挂载测试](../../../tests/test_session_sandbox.py)。

## 两个聊天同时修改怎么办

新建文件时，Agent 可以用以下参数调用 `write_file`，成功后拿到实际的 `path` 和 `version`。

```json
{"path": "角色/主角.md", "content": "主角是一位动作设计师。", "expected_version": null}
```

读取 `read_file("角色/主角.md")` 会得到正文和版本。网关以文件字节的 SHA-256 作为版本。修改时 `expected_version` 须传入读取到的值，并提交完整新正文。若另一个聊天已先保存，网关返回 409。此时重新读取、核对两边的改动，再用新版本写入。创建时传 `null` 遇到已有同名文件也会得到冲突。

工具使用工作区相对路径，目录用 `/` 分隔，根目录用空字符串。文本读写上限为 256 KiB，编码为 UTF-8。网关在锁内核对版本，并用临时文件原子替换目标。启用云端沙箱后，前台命令会持有独占租约，期间面板可能提示工作区正在使用。[网关读写实现](../../../filesystem_service/files.py) · [命令执行和项目卷](../sandbox/README.md#工作目录与租约)

项目记忆的删除也在锁内核对文本版本。Agent 的 `delete_memory_file` 经服务内部 `DELETE /workspaces/{owner}/{project}/memory-file` 接口删除 `memory/` 下单个文本文件，用户侧项目接口仍只有文件浏览与读取，没有对应的删除入口。[项目记忆](../agent/memory.md)

## 会话绑定与项目删除

| 操作 | 接口和语义 |
| --- | --- |
| 创建或列出 | `POST /workspaces` 接收 `{"name":"角色制作","execution_environment":"windows"}`。传 `"sandbox"` 创建云端项目，省略位置时采用账号偏好。重试使用相同的 `Idempotency-Key`，显式修改位置会返回 409。`GET /workspaces` 列出当前账号的项目及各自位置。 |
| 绑定聊天 | `POST /chat` 和首轮 `PUT /sessions/{id}/turns/{turn_id}` 接受 `workspace_id`。后续轮次恢复已绑定的项目，显式指定其他项目返回 409。会话摘要和详情都会返回该字段，普通聊天的值为 `null`。 |
| 按聊天浏览 | `GET /sessions/{id}/files?path=角色` 列目录，`GET /sessions/{id}/file?path=角色/主角.md` 预览文本。可附带 `execution_environment=windows` 或 `sandbox` 校验页面显示的位置。若位置已变，返回 409。 |
| 删除聊天 | `DELETE /sessions/{id}` 清理普通聊天在本机和云端的文件及原件。删除一段项目聊天保留项目目录、原件和记忆。 |
| 按项目浏览 | `GET /workspaces/{id}/files?path=角色` 列出直接子项，省略路径时打开项目根目录。`GET /workspaces/{id}/file?path=角色/主角.md` 返回 `path`、`content` 和 `version`。 |
| 移除项目 | `DELETE /workspaces/{id}` 成功返回 204，永久清理项目、其聊天和工作区文件，停止相关生成任务。单独删除一段聊天时，项目文件保留。 |

项目所有者、会话绑定和待完成的创建或删除状态保存在 PostgreSQL。上传、命令或文件工具用过的普通聊天位置都登记在 `moegal_session_upload_dirs`。删除时转入 `moegal_upload_cleanup`，即使没有上传过附件也能回收目录。若某端离线或卷仍被占用，另一端可以独立清理。跨服务的操作中断后，Harness 会在服务恢复可用时重试。[项目恢复流程](../../../moegal_factory/app.py) · [工作区后端测试](../../../tests/test_workspaces.py)

工作区配置、备份、迁移和独立网关的读写验收见 [Filesystem 运维说明](../../../filesystem_service/README.md)。

启用云端共享卷时，每个普通聊天和每个项目各有独立的 XFS 硬配额，使用节点的 `project_mib` 和 `project_inodes` 配置。项目原件与项目目录共用这份配额，普通聊天原件按[上传限制](uploads.md)单独计量。[资源配置](../../../sandbox_service/README.md#调整节点资源)。
