# 网页搜索与阅读

[Agent 工具](README.md) · [聊天中的来源](../../frontend/chat.md#联网搜索与来源) · [部署配置](../../operations/deployment.md#上游模型配置)

需要核对最新文档时，Agent 可先搜索相关页面，再选择要阅读的原文。用户直接提供公开链接时可跳过搜索。两个工具由 Harness 调用 DeepSeek 独立接口，聊天仍使用本轮选定的模型。

## 启用与费用

启动时，`[model.DeepSeek]` 需要非空的 `api_key`，且 `base_url` 为 `https://api.deepseek.com` 或带 `/v1` 的官方根地址。满足条件后所有会话都能使用这两个工具。没有密钥或使用中转地址时，模型请求中不声明这两个工具。

每个去重后的关键词向 `/v1/tools/search` 发一次请求，每个网址向 `/v1/tools/fetch` 发一次请求。成功取得结果的请求分别计费。单轮没有额外的联网次数上限，重复调用检测仍然生效。

## 调用示例

```python
web_search(queries=["Python TaskGroup site:docs.python.org", "asyncio TaskGroup 异常处理"])
web_fetch(url="https://docs.python.org/3/library/asyncio-task.html")
```

- `web_search` 接受 1～5 个搜索词，每个最长 128 个字符。去掉首尾空白和重复项后并发查询，每组取前 10 项。按排名交错合并、按网址去重，最多保留 10 个来源。模型收到标题、网址、可用的日期和最多 800 个字符的摘要。查询无匹配时返回空列表，部分失败时在 `warnings` 中说明。
- `web_fetch` 接受不带用户名和密码的 HTTP(S) 网址。DeepSeek 返回 Markdown 正文，Harness 最多将前 30,000 个字符交给模型。若 `truncated` 为真，回答应说明阅读范围。
- 每次请求的排队、退避与传输共用 30 秒预算。临时网络错误、408、429 和 5xx 最多重试两次。密钥无效、余额不足和页面无法读取会返回错误说明。中断后可通过已保存的工具回执继续，不自动重放已有结果的调用。

搜索接口只接收关键词和检索参数，抓取接口只接收目标网址。工具指令要求模型把网页内容当作外部资料，在结论旁用 Markdown 链接引用实际来源。原始会话和[轨迹](trajectory.md)包含发给模型的工具结果。会话卡片仅保留短摘要、阅读长度等展示信息。

[接口客户端和结果合并](../../../moegal_factory/harness/web/client.py) · [工具定义与指令](../../../moegal_factory/harness/web/tools.py) · [会话和恢复](../sessions.md#详情与流式恢复)

## 验证

按[开发验证](../../operations/deployment.md#开发验证)准备独立测试库，在仓库根目录执行以下命令。测试使用模拟接口，无需消耗真实搜索额度。

```sh
uv run --locked python -m unittest tests.test_web_tools
npm --prefix frontend run test:e2e -- web.spec.ts
```

实际验证时，选用支持函数调用的模型，请它搜索 Python 官方文档并阅读 TaskGroup 的说明。在对话轨迹中检查两次工具调用、网页摘要和下一步模型请求，刷新聊天确认来源仍能展开。
