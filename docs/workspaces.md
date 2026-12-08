# 项目与文件

[项目 Wiki](README.md)

在项目聊天里说「把角色设定保存到 `角色/主角.md`」，Agent 可以写文件，你可以在右上角的文件夹面板预览。换到同一项目的另一个聊天，仍能打开和修改这份设定。项目文件位于 Filesystem 管理的磁盘目录，模型回复是否成功和文件是否已写入可以分别核对。

## 从创建项目到预览文件

1. 在侧栏「项目」旁创建项目，点项目名展开聊天列表，点项目行右侧的铅笔开始项目聊天。新聊天页也能在模型旁选择项目，切换时保留输入内容。发送第一条消息后，服务端保存 `workspace_id` 绑定。侧栏「新对话」打开普通聊天，「最近」只列普通聊天。
2. 项目会话开始时，`Workspaces.open` 校验登录用户和项目状态。普通回复与流式回复经过同一处 `prepare_tools`，为获得授权的项目会话装配 `list_directory`、`read_file`、`write_file`。[项目归属](../moegal_factory/workspaces/store.py) · [工具装配](../moegal_factory/harness/tools.py)
3. 新建文件时，模型可以用下面的参数调用 `write_file`。工具返回实际写入的 `path` 和 `version`。写入成功后，即使这轮回复稍后中断，文件也会保留。

   ```json
   {"path": "角色/主角.md", "content": "主角是一位动作设计师。", "expected_version": null}
   ```

4. 打开右上角文件夹。面板经 Harness 的目录和正文接口访问同一网关，每次都会核对项目归属。磁盘位置形如 `<workspace_root>/<用户 UUID>/<项目 UUID>/角色/主角.md`。[文件面板](../frontend/src/workspaces/file-panel.tsx) · [项目路由](../moegal_factory/workspaces/routes.py) · [文件客户端](../moegal_factory/workspaces/client.py)

项目中的 `user_upload/` 由用户管理，Agent 对原件只有读取权限。同项目的其他聊天也能引用这些文件。操作与示例见[上传文件](uploads.md)。

## 两个聊天同时修改怎么办

读取 `read_file("角色/主角.md")` 会得到正文和版本。网关以文件字节的 SHA-256 作为版本。修改时 `expected_version` 须传入读取到的值，并提交完整新正文。若另一个聊天已先保存，网关返回 409。此时重新读取、核对两边的改动，再用新版本写入。创建时传 `null` 遇到已有同名文件也会得到冲突。

工具使用项目内相对路径，目录用 `/` 分隔，根目录用空字符串。文本读写上限为 256 KiB，编码为 UTF-8。网关在锁内核对版本，并用临时文件原子替换目标。启用项目沙箱后，前台命令会持有独占租约，期间面板可能提示工作区正在使用。[网关读写实现](../filesystem_service/files.py) · [命令执行和项目卷](tasks.md)

## 会话绑定与项目删除

| 操作 | 接口和语义 |
| --- | --- |
| 创建或列出 | `POST /workspaces` 接收 `{"name":"角色制作"}`，返回项目及 ID。网页在重试创建时复用 `Idempotency-Key`。`GET /workspaces` 列出当前账号的项目。 |
| 绑定聊天 | `POST /chat` 和首轮 `PUT /sessions/{id}/turns/{turn_id}` 接受 `workspace_id`。后续轮次恢复已绑定的项目，显式指定其他项目返回 409。会话摘要和详情都会返回该字段，普通聊天的值为 `null`。 |
| 浏览文件 | `GET /workspaces/{id}/files?path=角色` 列出直接子项，省略路径时打开项目根目录。`GET /workspaces/{id}/file?path=角色/主角.md` 返回 `path`、`content` 和 `version`。 |
| 移除项目 | 项目行「⋯」中的「移除项目」需要确认。`DELETE /workspaces/{id}` 成功返回 204，永久清理项目、其聊天和工作区文件，停止相关生成任务。单独删除一段聊天时，项目文件保留。 |

项目所有者、会话绑定和待完成的创建或删除状态保存在 PostgreSQL。跨服务的操作中断后，Harness 会在服务恢复可用时重试。[项目恢复流程](../moegal_factory/app.py) · [工作区后端测试](../tests/test_workspaces.py) · [文件面板浏览器测试](../frontend/tests/workspaces.spec.ts)
