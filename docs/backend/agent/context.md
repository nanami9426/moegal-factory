# 上下文管理

[后端](../README.md) · [Agent](README.md) · [网页上的用量与压缩操作](../../frontend/chat.md#上下文用量与手动压缩)

长对话中，页面仍显示原始聊天，模型的一次请求则可以只带早期摘要、近期消息和当前任务需要的通知。理解一次压缩，要分别看它何时发生、模型随后收到了什么，以及这份较短的历史是否保存成功。

## 何时触发

| 入口 | 条件与处理 |
| --- | --- |
| 自动 | 每次请求回复模型前估算上下文用量。达到模型窗口的 80%，或达到「窗口减去请求指定的最大输出 token 数」时，先精简旧消息。如果估算仍超过或达到门槛，再尝试摘要旧对话。 |
| 手动 | 调用 `POST /sessions/{id}/compact`，传入 UUID 格式的 `request_id` 和可选的 `model`。同一操作重试沿用 ID。回复期间提交的压缩会等本轮结束，并排在下一条待发消息前。 |
| 上游报超窗 | 收到可识别的上下文过长错误时，缩短近期保留范围，对同一步模型请求重试一次。已执行的工具结果可继续使用。若无法缩短或再次超窗，会提示缩短提问或选择更大的窗口。 |

`ContextCompaction` 从尾部按估算 token 划出近期消息，通常以窗口和当前消息大小两者中较小值的 16% 为目标，超窗重试时用 8%。边界以整条消息为单位，手动压缩还会保护从最近用户提问起的内容。[触发条件与边界算法](../../../moegal_factory/harness/compaction.py)

## 哪些内容会缩短

1. **先精简旧工具结果。** 旧 `read_file` 的路径和版本都与后一次读取相同时，用提示替换前一次的重复正文。旧 `run_command` 的过长标准输出或错误保留开头和末尾，原有工具调用 ID 继续配对。
2. **再处理旧后台任务。** 终态通知落在近期范围外，且收到它的那一轮已经保存最终回复时，才折叠该任务。旧提交提醒可省去。预算内逐条展示的通知保留任务 ID、状态及退出码等结构化字段，移除重复原始提问和大段输出。失败等非成功终态有标准错误时保留末尾至多 256 个字符。未获最终回复的当前失败通知保留原文，即使本轮工具调用已经跨过压缩边界。[终态精简逻辑](../../../moegal_factory/chat/jobs.py)
3. **需要时让当前模型写摘要。** 摘要提示要求保留用户目标、约束、已有决定、文件版本、关键结果、错误及待办。`_carry_events_and_prompt` 检查摘要遗漏的最近用户提问和结构化事件，从精简后的消息里取出原文，插入摘要之后。只有回填后确实比精简视图更短，才采用这份摘要。

一次压缩中，**所有符合折叠条件的旧任务共用模型窗口的 1%，最多 1,024 个估算 token**。估算包含通知标签里的任务 ID。预算内从最近收到的终态通知开始保留明细，更早的按成功、失败、超时、取消、中断汇总成一条 `<task_history>`。概况也计入预算。极小窗口只保留折叠总数，连总数都放不下时省略概况。近期通知和仍待本轮处理的失败保留原文。尚未触发压缩时，Agent 继续接收执行器返回的原始结果。[预算与终态计数](../../../moegal_factory/harness/task_history.py)

例如，前五次动作导出都已成功，第六次「跳跃」失败，用户要求「只查原因，别重新导出」。假设旧任务预算能容纳两条明细和一条概况，模型会看到下列内容（任务 ID 在示意中缩写）。

```text
已折叠 3 个后台任务（成功 3）。可用 search_tasks 回查。
T4  挥手  成功
T5  转身  成功
T6  跳跃  失败，Missing bone: Root
用户：只查原因，别重新导出。
```

用户追问第一次「待机」导出的警告时，Agent 可用 `search_tasks` 找到 T1，再用 `get_task_result` 读取结果。连续压缩和重启后，压缩器仍按当前原始会话中的唯一任务 ID 统计，用新概况替换上一份。[历史任务回查案例](tasks.md#找回上周导出的警告) · [20 与 200 条通知、连续压缩和恢复测试](../../../tests/test_compaction.py)

上传文件通过 ID、名称、大小和路径进入当前提问，原件可在压缩后按 ID 重读。[附件读取示例](../filesystem/uploads.md#按-id-读取原件)

## 图片输入与历史图片

图片的图号随轮次和附件 ID 保存，持久化历史及恢复检查点只保留图片引用。每次请求由 `ImageContext` 在压缩后解析引用。Responses 在用户输入和工具结果中发送 `input_image` 块，Chat Completions 使用 `image_url` 块。图号标签紧邻图片，普通附件仅传递元数据。

优先保留本轮用户图片和本轮工具刚读取的图片，再按从近到远的顺序选择历史图片。每次请求最多 24 张、编码前合计 24 MiB；单图最长边 2048 px、最多 2 MiB。符合预算的静态图片直接传递，超限图等比缩小，GIF 使用首帧。图片原件仍保持原尺寸及格式。尚无上游用量时为新图按 1024 token 保守估算，已有上游用量不重复计费。

历史图片超出预算、原件删除或当前模型不支持图片时，用可读文本标记替代视觉内容。压缩摘要保留相关图片的图号与视觉结论，`list_images` 和 `read_image` 可找回更早的图片。旧图并没有被从会话记录中删除。

[视觉投影](../../../moegal_factory/harness/images.py) · [压缩实现](../../../moegal_factory/harness/compaction.py) · [上游与预算测试](../../../tests/test_images.py)

要核对某次压缩后模型究竟看到了哪几张图，打开该次上游请求的「输入」。轨迹会按发送顺序展示图片块，也能定位 `read_image` 的结果首次进入了哪次请求。[排查一次读图调用](../../frontend/trajectory.md#排查一次-read_image)

## 上游模型收到的消息

### OpenAI 的工具续答

[执行环境](../sessions.md#执行环境偏好)随提问保存。模型的每次请求都包含本轮位置和命令可用性。选择 Windows 时，指令说明使用 PowerShell、本机没有沙箱隔离、原件位于 `user_upload/`。模型还能看到本轮用的是项目共享目录还是普通聊天的独立目录。普通聊天在所属服务内跨轮保留文件，更改新建位置不会搬迁它们。旧任务通知保留原执行位置，切换环境后可以区分不同机器的结果。可在[对话轨迹](trajectory.md)对照两轮请求，或运行[命令分发测试](../../../tests/test_execution_environment.py)。

选择[思考强度](../sessions.md#模型思考强度)后，Harness 从本轮模型快照读取档位。选「默认」时不发送强度参数。选定的档位适用于本轮回复、工具续答和自动重试。独立生成标题和压缩摘要仍用模型默认值。[每轮请求设置](../../../moegal_factory/harness/run.py)

| 上游接口 | 选择「最高」时的请求片段 | 选择「关闭」时的请求片段 |
| --- | --- | --- |
| OpenAI Responses | `{"reasoning":{"effort":"max"}}` | `{"reasoning":{"effort":"none"}}` |
| DeepSeek Chat Completions | `{"thinking":{"type":"enabled"},"reasoning_effort":"max"}` | `{"thinking":{"type":"disabled"}}` |

每个模型只接受目录中列出的选择。其他声明支持档位的 Chat Completions 供应商使用 `reasoning_effort`。可通过[DeepSeek 测试](../../../tests/test_effort.py)和 [OpenAI 测试](../../../tests/test_responses.py)查看模拟上游收到的请求。

OpenAI 使用 Responses API。Harness 设置 `store: false`，从本地历史和检查点构造每次请求，不使用 `previous_response_id`。工具续答时 SDK 会回传同一上游提供的加密推理项。只有本地执行所需的历史保留这些字段，轨迹和下载的 JSON 都会隐藏密文。

例如模型调用 `list_uploads` 后，第二次请求里用 `call_id` 将调用和结果配对。下面节选[离线模拟](../../../tests/test_responses.py)的请求，省略了指令、工具定义和其他输入项，示例 ID 已缩短。

```json
{
  "model": "gpt-6.3-astra",
  "store": false,
  "stream": true,
  "input": [
    {"role": "user", "content": "查看附件"},
    {"type": "reasoning", "id": "rs_1", "summary": []},
    {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "list_uploads", "arguments": "{}"},
    {"type": "function_call_output", "call_id": "call_1", "output": ""}
  ]
}
```

### Chat Completions 的压缩示例

假设正在排查导出失败。用户说「只查原因，别重新导出」，任务报错 `Missing bone: Root`，Agent 已开始读取 `rig.json`。假设早期摘要只写了「正在排查女主待机动作导出失败」。下面以 Chat Completions 消息格式展示本地模拟上游的请求，两段 JSON 都截取 `messages` 中**摘要之后、`read_file` 结果之前**的部分。为突出共同结构，省略部分上游用于思考回传的 `reasoning_content` 等专用字段。

跳过回填时，这段只剩下读取配置的工具调用。

```json
[
  {
    "role": "assistant", "content": null,
    "tool_calls": [{"id":"call_1","type":"function","function":{"name":"read_file","arguments":"{\"path\":\"rig.json\"}"}}]
  }
]
```

当前实现调用 `_carry_events_and_prompt` 后，同一位置多出两条消息，分别是用户原话和后台通知。

```json
[
  {"role":"user","content":"只查原因，别重新导出。"},
  {
    "role": "user",
    "content": [
      {"text":"<background_task job_id=\"00000000-0000-4000-8000-000000000200\" stage=\"2\">","type":"text"},
      {"text":"{\"description\": \"导出女主待机动作\", \"state\": \"failed\", \"result\": {\"exit_code\": 1, \"stderr\": \"Missing bone: Root\"}, \"original_request\": \"导出女主待机动作。\"}","type":"text"},
      {"text":"</background_task>","type":"text"}
    ]
  },
  {
    "role": "assistant", "content": null,
    "tool_calls": [{"id":"call_1","type":"function","function":{"name":"read_file","arguments":"{\"path\":\"rig.json\"}"}}]
  }
]
```

这样，下一步模型可以用具体报错核对配置，同时遵守「别重新导出」。后台通知在上游使用 `role: "user"`，用 `<background_task>` 标明来源。已经保留在近期消息中的原话或通知会跳过回填。[工具跨越压缩边界及通知回填测试](../../../tests/test_compaction.py)

## 保存、恢复与用量

PostgreSQL 分开保存原始会话记录与压缩检查点。自动压缩随成功回复一起提交。手动压缩在有变化时保存。检查点记录对应的历史位置，恢复时先核对它是否属于当前历史，再把后续的新消息接到压缩视图后。想知道某一次是否确实写入，可以在[轨迹事件](trajectory.md)中查看检查点状态。[保存和恢复实现](../../../moegal_factory/chat/store.py)

一轮多次调用模型时，用量取最后一次请求的输入和输出。会话详情的 `context_usage` 保存最近一次成功回复的读数，`last_compaction` 提供上次压缩的时间、触发方式与前后估算，模型窗口取自 `context_window`。[用量计算](../../../moegal_factory/models/usage.py) · [会话字段](../../../moegal_factory/chat/schemas.py)

缓存命中率是这次请求的 `cache_read_tokens / input_tokens`。OpenAI Responses 的 `usage.input_tokens_details.cached_tokens` 对应缓存读取量，`cache_write_tokens` 只表示写入量。例如输入 1,353 个 token，读取 0 个、写入 1,169 个，本次命中率仍是 0%。

SDK 保存用量时会给缺失的缓存读取量补零。[ContextBreakdown](../../../moegal_factory/models/usage.py) 在保存前用回复元数据 `moegal_cache_read_reported` 记录上游是否提供了读取量。读取旧记录时，OpenAI 按标准用量保留零值，其他供应商没有缓存明细时仍显示「—」。

验证时，在[对话轨迹](../../frontend/trajectory.md)中找到本轮最后一次回复请求，对照 `response.completed` 里的 `response.usage` 和会话详情的 `context_usage`。刷新后，明确返回的零仍应是 `0`，缺少缓存统计时应是 `null`。[同步和流式回归测试](../../../tests/test_responses.py) · [旧会话测试](../../../tests/test_models.py)

## 缓存与续行

同一供应商、模型、执行环境和权限范围内，工具定义及顺序保持稳定；运行时状态和本轮日期追加在历史尾部。Pydantic AI 从首次请求起发送固定的消息 framing 说明，避免第一次追加控制指令时改写开头。等待后台任务时需要结束本轮，只调整 `tool_choice`，不移除工具声明。

项目记忆的使用指引固定在项目工具集中。Harness 不会将记忆文件自动加入新会话、后续轮次或压缩后的历史；Agent 按需读取的内容作为普通工具结果处理。其他会话更新记忆时，不改写当前会话已有的缓存前缀。[项目记忆](memory.md)

切换模型或执行环境、权限范围变化、上下文压缩或供应商缓存过期都会正常改变缓存。实际命中由上游返回的缓存 token 确认，Harness 使用 `WarnOnCacheBusts` 监测同一模型下的异常下降。[请求构造](../../../moegal_factory/harness/run.py) · [前缀与长任务测试](../../../tests/test_execution_policy.py)
