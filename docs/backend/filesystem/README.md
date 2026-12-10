# 文件系统与项目工作区

[后端](../README.md) · [网页项目面板](../../frontend/projects.md) · [上传原件](uploads.md)

在项目聊天里让鸽酱保存 `角色/主角.md`，同一项目的其他聊天也能读取它。Harness 在 PostgreSQL 中保存项目归属和会话绑定，Filesystem 网关把文件写在 `<workspace_root>/<用户 UUID>/<项目 UUID>/角色/主角.md`。工具写入成功后，即使本轮回复随后中断，文件也会保留。

## 面板和 Agent 如何访问同一文件

- **网页预览**　文件面板请求 Harness 的目录或正文接口。Harness 核对项目归属后，通过文件客户端访问网关。[项目路由](../../../moegal_factory/workspaces/routes.py) · [文件客户端](../../../moegal_factory/workspaces/client.py)
- **模型读写**　项目会话开始时，`Workspaces.open` 校验用户和项目状态。同步与流式回复都经 `prepare_tools` 装配 `list_directory`、`read_file`、`write_file`，再通过同一客户端读写。[项目归属](../../../moegal_factory/workspaces/store.py) · [Agent 工具](../agent/README.md#本轮有哪些工具)
- **命令读写**　项目沙箱直接挂载项目目录，前台命令与网关通过租约协调访问。用户上传的原件另存，在项目的 `user_upload/` 中只读可见。[沙箱与卷](../sandbox/README.md#工作目录与租约) · [原件归属](uploads.md)

## 两个聊天同时修改怎么办

新建文件时，Agent 可以用以下参数调用 `write_file`，成功后拿到实际的 `path` 和 `version`。

```json
{"path": "角色/主角.md", "content": "主角是一位动作设计师。", "expected_version": null}
```

读取 `read_file("角色/主角.md")` 会得到正文和版本。网关以文件字节的 SHA-256 作为版本。修改时 `expected_version` 须传入读取到的值，并提交完整新正文。若另一个聊天已先保存，网关返回 409。此时重新读取、核对两边的改动，再用新版本写入。创建时传 `null` 遇到已有同名文件也会得到冲突。

工具使用项目内相对路径，目录用 `/` 分隔，根目录用空字符串。文本读写上限为 256 KiB，编码为 UTF-8。网关在锁内核对版本，并用临时文件原子替换目标。启用项目沙箱后，前台命令会持有独占租约，期间面板可能提示工作区正在使用。[网关读写实现](../../../filesystem_service/files.py) · [命令执行和项目卷](../sandbox/README.md#工作目录与租约)

项目记忆的删除也在锁内核对文本版本。Agent 的 `delete_memory_file` 经服务内部 `DELETE /workspaces/{owner}/{project}/memory-file` 接口删除 `memory/` 下单个文本文件，用户侧项目接口仍只有文件浏览与读取，没有对应的删除入口。[项目记忆](../agent/memory.md)

## 会话绑定与项目删除

| 操作 | 接口和语义 |
| --- | --- |
| 创建或列出 | `POST /workspaces` 接收 `{"name":"角色制作"}`，返回项目及 ID。重试创建时可复用 `Idempotency-Key`。`GET /workspaces` 列出当前账号的项目。 |
| 绑定聊天 | `POST /chat` 和首轮 `PUT /sessions/{id}/turns/{turn_id}` 接受 `workspace_id`。后续轮次恢复已绑定的项目，显式指定其他项目返回 409。会话摘要和详情都会返回该字段，普通聊天的值为 `null`。 |
| 浏览文件 | `GET /workspaces/{id}/files?path=角色` 列出直接子项，省略路径时打开项目根目录。`GET /workspaces/{id}/file?path=角色/主角.md` 返回 `path`、`content` 和 `version`。 |
| 移除项目 | `DELETE /workspaces/{id}` 成功返回 204，永久清理项目、其聊天和工作区文件，停止相关生成任务。单独删除一段聊天时，项目文件保留。 |

项目所有者、会话绑定和待完成的创建或删除状态保存在 PostgreSQL。跨服务的操作中断后，Harness 会在服务恢复可用时重试。[项目恢复流程](../../../moegal_factory/app.py) · [工作区后端测试](../../../tests/test_workspaces.py)

工作区配置、备份、迁移和独立网关的读写验收见 [Filesystem 运维说明](../../../filesystem_service/README.md)。

启用项目沙箱时，每项目的 XFS 硬配额由节点的 `project_mib` 和 `project_inodes` 配置，与上传原件共用；应用层的单文件和附件目录限制不随之改变。[资源配置](../../../sandbox_service/README.md#调整节点资源)。
