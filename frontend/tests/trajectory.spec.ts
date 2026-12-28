import { expect } from "@playwright/test"
import { test, sessionId } from "./chat-fixture"

test("shows image budget, origins and persisted choices on a narrow screen", async ({ page, history }) => {
  await page.setViewportSize({ width: 390, height: 800 })
  const chat = history.save("检查渲染", "已确认")
  const base = "/sessions/" + sessionId + "/trajectory"
  const row = { id: "summary", label: "摘要模型", kind: "model", turn: chat.turns[0].id,
    purpose: "压缩摘要", attempt: 1, step: 1, revision: 1, status: "completed",
    source: "上游", protocol: "chat_completions", image_count: 0, checkpoint: "saved" }
  const budget = {
    sent_count: 0, sent_bytes: 0, count_limit: 24, byte_limit: 24 * 1024 * 1024,
    new_count: 1, reasons: ["provider"],
    items: [
      { source_id: "photo", turn_id: chat.turns[0].id, state: "offloaded", new: true, call_id: "render-step" },
      { source_id: "old", state: "offloaded" }, { source_id: "never", state: "unsent" },
      { source_id: "gone", state: "deleted" }, { source_id: "text-only", state: "unsupported" },
    ],
  }
  await page.route(url => url.pathname === base, route => route.fulfill({ json: { items: [row], before: null, cursor: 1 } }))
  await page.route(url => url.pathname === base + "/events", route => route.fulfill({ contentType: "text/event-stream", body: "" }))
  await page.route(url => url.pathname === base + "/summary", route => route.fulfill({ json: { ...row, body: {
    input: { messages: [] }, wire_images: [], image_budget: budget,
  } } }))
  await page.goto("/c/" + sessionId)
  await page.getByRole("button", { name: "对话轨迹", exact: true }).click()
  const model = page.locator('[data-entry="summary"]')
  await model.getByRole("button", { name: /摘要模型/ }).click()
  await expect(model.getByText("图片卸载已保存")).toBeVisible()
  await model.getByText(/图片预算.*本次卸载 1 张/).click()
  const details = model.locator(".trace-budget")
  for (const label of ["24.0 MiB", "上游图片限制", "文字占位 5 处", "此前已卸载", "超限未送达",
    "已删除或不可读取", "模型不支持视觉", "调用 ID render-step", chat.turns[0].id]) {
    await expect(details).toContainText(label)
  }
  expect(await details.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
})

test("shows a rejected Responses stream and its tool inputs", async ({ page, history }) => {
  const chat = history.save("查看文件", "")
  const turn = chat.turns[0]
  Object.assign(turn, { status: "failed", resumable: true, error: "model_request_rejected" })
  const base = "/sessions/" + sessionId + "/trajectory"
  const error = { code: "invalid_request_error", message: "工具参数有误" }
  const row = { id: "model", label: "gpt-6.3-astra", kind: "model", turn: turn.id, purpose: "回复",
    attempt: 1, step: 2, revision: 1, status: "failed", source: "上游", protocol: "responses", http_status: 200,
    reason: error, wire_version: 1, image_count: 1, usage: { input_tokens: 80, output_tokens: 5, cache_read_tokens: 40 } }
  const body = {
    input: { instructions: "请用中文回答", input: [
      { role: "user", content: [{ type: "input_text", text: "查看文件" }] },
      { type: "reasoning", summary: [] },
      { type: "function_call", name: "read_image", arguments: "{}", call_id: "call_1" },
      { type: "function_call_output", call_id: "call_1", output: [
        { type: "input_text", text: "附件内容" }, { type: "input_image", image_url: { omitted: true } },
      ] },
    ] },
    wire_images: [{ message: 3, part: 1, state: "deleted", call_id: "call_1", media_type: "image/png" }],
    chunks: [{ type: "response.output_text.delta", delta: "部分回复" }, { type: "response.failed", response: { error } }],
  }
  await page.route(url => url.pathname === base, route => route.fulfill({ json: { items: [row], before: null, cursor: 1 } }))
  await page.route(url => url.pathname === base + "/events", route => route.fulfill({ contentType: "text/event-stream", body: "" }))
  await page.route(url => url.pathname === base + "/model", route => route.fulfill({ json: { ...row, body } }))
  await page.goto("/c/" + sessionId)
  await expect(page.getByRole("alert")).toContainText("模型请求被拒绝")
  await page.getByRole("button", { name: "对话轨迹", exact: true }).click()
  const model = page.locator('[data-entry="model"]')
  await model.getByRole("button", { name: /gpt-6.3-astra/ }).click()
  await expect(model.getByText(/Responses.*缓存读取 40 token/)).toBeVisible()
  await expect(model.getByText("部分回复", { exact: true })).toBeVisible()
  await expect(model.getByText("上游错误事件", { exact: true })).toBeVisible()
  await model.getByRole("button", { name: "输入", exact: true }).click()
  await model.getByText("请求指令", { exact: true }).click()
  for (const text of ["请用中文回答", "查看文件", "调用 read_image", "工具结果", "附件内容", "图片已删除"])
    await expect(model.getByText(text, { exact: true })).toBeVisible()
  await model.getByRole("button", { name: "定位图片块 1" }).click()
  await expect(model.locator("[data-slot]")).toBeFocused()
})

test("shows the upstream billing error on a failed reply and opens the response by default", async ({ page, history }) => {
  const chat = history.save("你好", "")
  const turn = chat.turns[0]
  Object.assign(turn, { status: "failed", resumable: true, error: "upstream_quota_exceeded" })
  const base = "/sessions/" + sessionId + "/trajectory"
  const reason = { status_code: 429, code: "insufficient_quota", message: "余额不足，请充值" }
  const common = { turn: turn.id, attempt: 1, step: 1, purpose: "回复", status: "failed", revision: 1,
    kind: "model", source: "上游", wire_version: 1, image_count: 0 }
  const first = { ...common, id: "a", label: "旧模型调用", reason: { status_code: 402 }, http_status: 402 }
  const failed = { ...common, id: "b", label: "模型调用", reason, http_status: 429 }
  const streamed = { ...common, id: "c", label: "流式模型调用", reason, http_status: 200 }
  const legacy = { ...streamed, id: "d", status: "interrupted", label: "旧流式调用", reason: { type: "GeneratorExit" } }
  const rows = [first, failed, streamed, legacy]
  await page.route(url => url.pathname === base, route => route.fulfill({ json: { items: rows, before: null, cursor: 1 } }))
  await page.route(url => url.pathname === base + "/events", route => route.fulfill({ contentType: "text/event-stream", body: "" }))
  for (const row of rows) {
    await page.route(url => url.pathname === base + "/" + row.id, route => route.fulfill({ json: { ...row, body: {
      input: { messages: [{ role: "user", content: "你好" }] }, wire_images: [], error: row.reason,
      ...(row.http_status === 200 ? { chunks: [{ error: reason }] } : { wire_response: { error: reason } }),
    } } }))
  }
  await page.goto("/c/" + sessionId)
  await expect(page.getByRole("alert")).toContainText("上游模型余额不足或额度已耗尽")
  await expect(page.getByRole("button", { name: "继续回答" })).toBeVisible()
  await page.getByRole("button", { name: "对话轨迹", exact: true }).click()
  const panel = page.getByRole("complementary", { name: "对话轨迹" })
  const model = panel.locator('[data-entry="b"]')
  await expect(model.getByRole("button")).toContainText("HTTP 429 · insufficient_quota · 余额不足，请充值")
  await model.getByRole("button").click()
  await expect(model.getByRole("button", { name: "输出", exact: true })).toHaveAttribute("aria-pressed", "true")
  await expect(model.locator("details", { has: page.getByText("上游响应 JSON", { exact: true }) }).locator("pre"))
    .toBeVisible()
  await model.getByRole("button", { name: "输入", exact: true }).click()
  await expect(model.getByText("你好", { exact: true })).toBeVisible()
  await expect(model.getByText("错误", { exact: true })).toBeVisible()
  const old = panel.locator('[data-entry="a"]')
  await old.getByRole("button").click()
  await expect(old.locator("pre", { hasText: "余额不足，请充值" })).toBeVisible()
  const stream = panel.locator('[data-entry="c"]')
  await expect(stream.getByRole("button")).toContainText("HTTP 200 · 错误 429")
  await stream.getByRole("button").click()
  await expect(stream.locator("details", { has: page.getByText("上游流式事件", { exact: true }) }).locator("pre"))
    .toContainText("余额不足，请充值")
  const oldStream = panel.locator('[data-entry="d"]')
  await oldStream.getByRole("button").click()
  await expect(oldStream.getByRole("button", { name: "输出", exact: true })).toHaveAttribute("aria-pressed", "true")
  await expect(oldStream.locator("details", { has: page.getByText("上游错误事件", { exact: true }) }).locator("pre"))
    .toBeVisible()
})

test("follows a read_image result to its wire image and loads its bytes on demand", async ({ page, history }) => {
  const chat = history.save("这张图是什么", "像素图")
  const base = "/sessions/" + sessionId + "/trajectory"
  const common = { turn: chat.turns[0].id, attempt: 1, step: 1, purpose: "回复", status: "completed", revision: 1 }
  const first = { ...common, id: "a", kind: "model", label: "模型 A", source: "上游", wire_version: 1,
    image_count: 0, executions: [{ id: "b", name: "read_image" }] }
  const tool = { ...common, id: "b", kind: "tool", label: "read_image", call_id: "call-1", requested_by: "a", consumed_by: "c" }
  const second = { ...first, id: "c", step: 2, label: "模型 B", image_count: 1, executions: [] }
  const title = { ...first, id: "d", purpose: "自动命名", label: "标题模型" }
  const png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a5xcAAAAASUVORK5CYII="
  const image = { type: "image", width: 1, height: 1, bytes: 74, media_type: "image/png", encoded_bytes: png.length,
    sha256: "abc", source_id: "attachment", call_id: "call-1", message: 1, part: 0, state: "available" }
  const payload = (url: unknown) => ({ messages: [{ role: "tool", tool_call_id: "call-1", content: "返回图片" },
    { role: "user", content: [{ type: "image_url", image_url: { url } }] }] })
  let imageReads = 0, exportReads = 0
  let deleted = false
  let revoke!: () => void
  const removal = new Promise<void>(resolve => { revoke = resolve })
  const entries = [first, tool, second, title]
  await page.route(url => url.pathname === base, route => route.fulfill({ json: { items: entries, before: null, cursor: 1 } }))
  await page.route(url => url.pathname === base + "/events", async route => {
    await removal
    return route.fulfill({ contentType: "text/event-stream",
      body: "id: 2\ndata: " + JSON.stringify({ items: [{ ...second, revision: 2, media_revision: 2 }] }) + "\n\n" })
  })
  for (const item of entries) {
    await page.route(url => url.pathname === base + "/" + item.id, route => route.fulfill({ json: { ...item,
      revision: deleted && item === second ? 2 : 1,
      body: item === second ? { input: payload(image), wire_images: [{ ...image, state: deleted ? "deleted" : "available" }] }
        : { input: { messages: [] }, wire_images: [] } } }))
  }
  await page.route(url => url.pathname === base + "/c/images/0", route => {
    imageReads++
    return route.fulfill({ contentType: "image/png", body: Buffer.from(png, "base64") })
  })
  await page.route(url => url.pathname === base + "/c/request.json", route => {
    exportReads++
    return route.fulfill({ json: payload("data:image/png;base64," + png) })
  })
  await page.goto("/c/" + sessionId)
  await page.getByRole("button", { name: "对话轨迹", exact: true }).click()
  const panel = page.getByRole("complementary", { name: "对话轨迹" })
  await expect(panel.getByRole("button", { name: /标题模型/ })).toBeHidden()
  await panel.getByRole("button", { name: /模型 A.*0 张图片/ }).click()
  await panel.getByRole("button", { name: "查看 read_image 执行" }).click()
  await expect(panel.getByRole("button", { name: /read_image.*工具执行/ })).toBeFocused()
  await panel.getByRole("button", { name: "查看发起调用的请求" }).click()
  await expect(panel.locator('[data-entry="a"]').getByRole("button", { name: "输出", exact: true })).toHaveAttribute("aria-pressed", "true")
  await panel.getByRole("button", { name: "查看使用此结果的请求" }).click()
  await expect(panel.getByRole("button", { name: /模型 B.*1 张图片/ })).toBeFocused()
  const details = panel.locator('[data-entry="c"]')
  await expect(details.getByText(/图片块 1 · 工具返回/)).toBeVisible()
  await details.getByRole("button", { name: "定位图片块 1" }).click()
  await expect(details.locator("[data-slot]")).toBeFocused()
  expect(imageReads).toBe(0)
  await details.getByText("预览发送的图片").click()
  await expect(details.getByRole("img")).toBeVisible()
  expect(imageReads).toBeGreaterThan(0)
  await details.getByRole("button", { name: "请求 JSON" }).click()
  await expect(details.getByRole("link", { name: "下载请求 JSON" })).toHaveAttribute("href", base + "/c/request.json")
  expect(exportReads).toBe(0)
  await details.getByRole("button", { name: /展开完整 JSON/ }).click()
  await expect(details.locator("pre")).toContainText("data:image/png;base64," + png)
  expect(exportReads).toBe(1)
  deleted = true
  revoke()
  await expect(details.getByText("图片已删除")).toBeVisible()
  await expect(details.getByText("预览发送的图片")).toHaveCount(0)
  await details.getByRole("button", { name: "请求 JSON" }).click()
  await expect(details.getByText(/此请求仅提供摘要/)).toBeVisible()
  await expect(details.getByRole("link", { name: "下载请求 JSON" })).toHaveCount(0)
  await expect(details.locator("pre")).not.toContainText(png)
})

for (const project of [false, true]) {
  test(`${project ? "project on mobile" : "desktop chat"} opens the live trajectory from the header`, async ({ page, history }) => {
    const workspace = { id: crypto.randomUUID(), name: "轨迹测试项目" }
    const chat = history.save("读文件", "读好了")
    let pageReads = 0, detailReads = 0
    if (project) {
      await page.setViewportSize({ width: 390, height: 844 })
      Object.assign(chat, { workspace_id: workspace.id })
      await page.route("**/workspaces", route => route.fulfill({ json: [workspace] }))
    }
    const context = { id: "a", turn: chat.turns[0].id, attempt: 1, step: 1, purpose: "回复",
      kind: "context", label: "系统指令", status: "completed", revision: 1 }
    const model = { ...context, id: "b", kind: "model", label: "test-vision", status: "running",
      source: "上游", contexts: [{ id: "a", label: "系统指令" }], revision: 2 }
    const base = "/sessions/" + sessionId + "/trajectory"
    await page.route(url => url.pathname === base, route => {
      pageReads++
      const earlier = new URL(route.request().url()).searchParams.has("before")
      return route.fulfill({ json: { items: earlier ? [context] : [model], before: earlier ? null : "b", cursor: 2 } })
    })
    let finish!: () => void
    const complete = new Promise<void>(resolve => { finish = resolve })
    await page.route(url => url.pathname === base + "/events", async route => {
      await complete
      return route.fulfill({ contentType: "text/event-stream",
        body: 'id: 3\ndata: ' + JSON.stringify({ items: [{ ...model, status: "completed", revision: 3 }] }) + '\n\n' })
    })
    await page.route(url => url.pathname === base + "/b", route => {
      detailReads++
      const isUpdate = new URL(route.request().url()).searchParams.get("include_input") === "false"
      return route.fulfill({ json: { ...model, revision: isUpdate ? 3 : 2, chunk_cursor: isUpdate ? 2 : 1, body: {
        ...(isUpdate ? {} : { input: { messages: [{ role: "tool", content: "文件正文" }] } }),
        chunks: [{ choices: [{ delta: { content: isUpdate ? "好了" : "读" } }] }],
      } } })
    })
    await page.route("**/trajectory/a", route => route.fulfill({ json: { ...context, body: { output: "你是测试模型。" } } }))

    await page.goto((project ? "/g/" + workspace.id : "") + "/c/" + sessionId)
    const trigger = page.getByRole("button", { name: "对话轨迹", exact: true })
    const neighbour = page.getByRole("button", { name: project ? "查看项目文件" : "当前聊天任务" })
    await expect(trigger).toBeVisible()
    expect((await trigger.boundingBox())!.x).toBeLessThan((await neighbour.boundingBox())!.x)
    expect(pageReads).toBe(0)
    await trigger.click()
    const panel = page.getByRole("complementary", { name: "对话轨迹" })
    const call = panel.getByRole("button", { name: /test-vision/ })
    const collapseAll = panel.getByRole("button", { name: "全部收起" })
    const close = panel.getByRole("button", { name: "关闭对话轨迹" })
    await expect(panel).toBeFocused()
    await expect(collapseAll).toBeDisabled()
    expect((await collapseAll.boundingBox())!.x).toBeLessThan((await close.boundingBox())!.x)
    if (project) expect((await panel.boundingBox())!.width).toBe(390)
    await expect(call).toContainText("进行中")
    expect(detailReads).toBe(0)
    await call.click()
    await expect(panel.getByText("文件正文", { exact: true })).toBeVisible()
    const contextLink = panel.getByRole("button", { name: "系统指令", exact: true })
    const contextRow = panel.getByRole("button", { name: /系统指令.*上下文注入/ })
    await contextLink.click()
    await expect(contextRow).toBeFocused()
    await expect(panel.getByText("你是测试模型。")).toBeVisible()
    await expect(call).toHaveAttribute("aria-expanded", "true")
    finish()
    await expect(call).toContainText("已完成")
    await panel.getByRole("button", { name: "输出", exact: true }).click()
    await expect(panel.locator("pre", { hasText: /^读好了$/ })).toBeVisible()
    await panel.getByRole("button", { name: "加载较早记录" }).click()
    await expect(contextRow).toHaveAttribute("aria-expanded", "true")
    await contextRow.click()
    await expect(contextRow).toHaveAttribute("aria-expanded", "false")
    await expect(call).toHaveAttribute("aria-expanded", "true")
    await contextRow.click()
    await expect(contextRow).toHaveAttribute("aria-expanded", "true")
    await expect(call).toHaveAttribute("aria-expanded", "true")
    await collapseAll.click()
    await expect(panel).toBeVisible()
    await expect(collapseAll).toBeDisabled()
    await expect(contextRow).toHaveAttribute("aria-expanded", "false")
    await expect(call).toHaveAttribute("aria-expanded", "false")
    await expect(panel.getByText("你是测试模型。")).toHaveCount(0)
    await expect(panel.getByText("文件正文", { exact: true })).toHaveCount(0)
    await page.keyboard.press("Escape")
    await expect(panel).toBeHidden()
    await expect(trigger).toBeFocused()
  })
}
