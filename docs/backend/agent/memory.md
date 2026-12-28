# 项目记忆

[Agent](README.md) · [上下文管理](context.md) · [项目文件面板](../../frontend/projects.md)

同一个项目的聊天共用记忆。告诉鸽酱「记住这个项目的动画使用 60 FPS」，它可以把这条规范保存在项目目录中；换一段项目聊天，再询问动画规范，它可以主动找回之前的记忆。普通聊天没有项目记忆。

## 记忆存在哪里

首次记录时，Agent 可以直接调用 `write_file` 新建 `memory/MEMORY.md` 和主题文件。新建时传 `expected_version: null`，写入会自动创建缺少的父目录。

```text
memory/
├── MEMORY.md      # 主题与文件路径的简短索引
└── animation.md   # 动画规范及来源
```

`MEMORY.md` 是约定的索引入口，具体主题由 Agent 自主组织。记忆是与项目文件一起保存的 UTF-8 Markdown，不依赖创建它的会话。删除聊天不会删除记忆；移除项目则会连同工作区一起清理。

## 如何维护和读取

- 记住用户明确要求保存的事项、长期项目规范、重要决定和已验证的经验。修正过时结论，不把每轮对话都复制进记忆。
- 需要项目背景时，通过 `read_file` 读取索引，再按需读取主题。缺少索引时可以通过 `list_directory` 查找现有记忆；没有目录即尚无记忆。
- 修改通过 `write_file` 保存，清理单个记忆文件通过 `delete_memory_file` 完成。两者均使用读取时取得的文件版本，避免覆盖或删除其他会话刚修改的内容。
- 添加、删除或重组主题时同步维护索引。用户可以在项目文件面板查看和下载记忆，请 Agent 修正或遗忘。普通文件管理接口不能修改、移动或删除记忆。

例如，Agent 读取 `memory/animation.md` 后，用户要求遗忘该规范。Agent 可以先更新索引，再用读取到的实际文件版本调用：

```json
{"path":"memory/animation.md","expected_version":"<read_file 返回的版本>"}
```

`delete_memory_file` 成功时返回 `{"path":"memory/animation.md","deleted":true}`。该工具只允许删除 `memory/` 下的单个文本文件，不会删除目录或其他项目资产。如果同一轮先执行过云端命令，`read_file`、`write_file` 和 `delete_memory_file` 会[自动复用当前沙箱](../sandbox/README.md#命令之后继续用文件工具)。

## 对上下文和缓存的影响

只有项目聊天会收到记忆维护指引和 `delete_memory_file`。普通聊天仍有 `manage_file` 等文件工具。[环境指令](../../../moegal_factory/harness/run.py)和[通用工具说明](../../../moegal_factory/harness/tools.py)不提项目记忆。普通聊天的文件工具访问根目录下的 `memory/` 时，[工作区客户端](../../../moegal_factory/workspaces/client.py)会拒绝操作，提示该路径已保留。

Harness 不在新会话、每次提问或压缩时自动读取、注入或刷新记忆。Agent 的实际读取结果像其他工具结果一样进入历史，因此记忆文件修改本身不会重写既有请求前缀。记忆是资料，不是系统指令，重要结论仍需结合当前用户要求和真实文件核实。

修正或遗忘记忆只影响项目里的文件，不会改写此前已保存的聊天历史。

[文件版本校验与删除](../../../filesystem_service/files.py) · [中断恢复](../../../moegal_factory/chat/recovery.py)

## 怎么验证

1. 在项目聊天里要求记住帧率，打开项目文件面板，预览 `memory/MEMORY.md` 和对应主题。
2. 新建同项目聊天，询问帧率并要求改成 30 FPS；刷新文件面板核对修改。
3. 请 Agent 遗忘该规范，核对对应主题和索引已清理。普通聊天或其他项目不能读取该项目记忆。
4. 新建普通聊天，发送「列出当前目录」。在[对话轨迹](../../frontend/trajectory.md)里展开首次回复的「请求 JSON」，核对文件工具里有 `manage_file`，没有 `delete_memory_file`。环境指令和工具说明里都不应出现「记忆」或 `memory/`。

例如，在云端项目里请鸽酱「先运行 `mkdir -p memory`，再用 `write_file` 记住项目帧率，并读回索引和主题」。本轮结束后在面板打开两份文件，确认内容与读回结果一致。[同轮写入和回读测试](../../../tests/test_file_management.py)

[项目记忆生命周期与权限测试](../../../tests/test_workspaces.py) · [工具可见性与按需加载测试](../../../tests/test_memory.py) · [保留路径报错测试](../../../tests/test_turn_routing.py) · [中断恢复测试](../../../tests/test_execution_policy.py)
