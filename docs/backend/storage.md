# 本机 SQLite 与云端 PostgreSQL

[项目 Wiki](../README.md) · [双端架构](../architecture.md) · [启动与配置](../operations/deployment.md#本地启动)

本机聊天可以在未启动 WSL、云端服务和 PostgreSQL 的 Windows 电脑上保存、重开和继续。本机与云端的用户、聊天、任务和工作区独立，工作台按来源合并展示。远程模型仍需要能连接到相应的供应商。

## 数据放在哪里

| 数据 | 本机 | 云端 |
| --- | --- | --- |
| 账号、偏好、项目索引、聊天、任务、轨迹、快照 | `database.path` 指定的 SQLite 文件 | `database.dsn` 连接的 PostgreSQL |
| 项目素材、普通聊天文件、原始附件、项目记忆 | `native.workspace_root` 下的账号与工作区目录 | Filesystem 管理的工作区卷 |
| 命令运行 | 本机 PowerShell | Sandbox，节点自己的 SQLite 队列与云端业务库分开 |

本机 `path = ""` 默认解析为 `%LOCALAPPDATA%\MoegalFactory\database\moegal.db`。同目录的 `-wal` 保存尚未合并到主文件的事务，`-shm` 支持并发读取。`.lock` 用于独占调度，文件留在目录中是正常现象。进程退出后系统会释放锁。

要保留完整项目，数据库和工作区目录都要备份。先正常退出本机 Harness，保留整个数据库目录及对应工作区。运行中只复制 `moegal.db` 可能遗漏最新提交。换到空库会生成新的本机用户 ID，原目录的文件不会自动关联到它。

## 存储接口与事务

[应用工厂](../../moegal_factory/app.py)只调用[数据库入口](../../moegal_factory/database.py)。`local` 打开 [SQLite](../../moegal_factory/storage/sqlite.py)，`cloud` 和无运行模式的旧部署打开 [PostgreSQL](../../moegal_factory/storage/postgres.py)。配置冲突或打开失败会报错。不会在另一个库中创建用户或重试提交。

- [连接与事务接口](../../moegal_factory/storage/__init__.py)统一查询、写入和连接借用。[SQL 方言](../../moegal_factory/storage/sql.py)处理表名、列表查询、时间比较和资源锁。
- [本机建表](../../moegal_factory/storage/sqlite_schema.py)与 SDK 的 `conversation_*` 历史表共用一个文件。本机用一个写连接排队写入，两个只读连接通过 WAL 读取已提交的内容。写事务在开始时取得写锁。云端通过连接池、行锁和 PostgreSQL 咨询锁协调并发。
- [会话适配](../../moegal_factory/storage/conversations.py)把 SDK 的会话保存绑定到调用者的事务。[回复保存](../../moegal_factory/chat/store.py)和任务通知已读状态、中止回执、执行检查点一起提交。若接纳提问失败，[附件绑定](../../moegal_factory/workspaces/uploads.py)也会回滚。复制本机原件时按原件 ID 互斥，其他聊天仍可写入。
- [恢复状态](../../moegal_factory/storage/sessions.py)、[任务检索与续答](../../moegal_factory/storage/tasks.py)、[轨迹与图片撤销](../../moegal_factory/storage/traces.py)分别处理两种数据库的差异。已删除的会话不会被迟到的回复重新创建。

## 如何验证

1. 使用[本机配置模板](../../harness.example.toml)，保留空的 `cloud_url` 和 `database.path`。执行 `python deploy.py harness start --mode local`，另开终端执行 `python deploy.py harness status --mode local`。应显示本机路径和 `wal`，无需 PostgreSQL 地址。
2. 创建本机项目，上传素材并发送消息。关闭本机服务后重新启动，检查本机身份、历史、附件与项目文件。尝试同时启动指向同一文件的第二个实例，应提示已有 Harness 正在调度。
3. 在[本机存储测试](../../tests/test_sqlite_storage.py)中，子进程在事务中直接退出。重开同一文件后，已提交记录保留，未提交记录消失，完整性和外键检查均通过。另有并发会话、附件回滚、任务恢复和工具回执用例。
4. [本机回归集](../../tests/test_local_sqlite.py)在禁止连接 PostgreSQL 时复用流式对话、压缩、图片轨迹和 MCP 文件测试。[双端测试](../../tests/test_dual_runtime.py)验证相同 ID 仍归不同的库，关闭本机后云端能独立续答。运行命令见[开发验证](../operations/deployment.md#开发验证)。
