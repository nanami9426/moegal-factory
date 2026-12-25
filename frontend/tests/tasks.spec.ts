import { expect } from "@playwright/test"
import { test } from "./chat-fixture"
import type { BackgroundTask } from "../src/chat/session"

test("shows a normal wait rather than a failed answer", async ({ page, history }) => {
  const session = history.save("等待后台", "安装仍在运行。")
  const job = crypto.randomUUID()
  Object.assign(session.turns[0], {
    status: "completed", waiting_for_tasks: true, waiting_task_ids: [job],
    tasks: [{ id: job, description: "安装依赖", command: "install dependency", state: "running",
      created: 1, started: 1, admitted: 1, queued: false, cancel_requested: false, result: null }],
  })
  await page.goto("/")
  await page.getByRole("link", { name: session.title, exact: true }).click()
  await expect(page.getByText("等待后台任务完成后自动继续")).toBeVisible()
  await expect(page.getByRole("button", { name: "继续回答" })).toHaveCount(0)
  await expect(page.getByRole("alert")).toHaveCount(0)
})

test("shows structured results and logs without assuming a shell command", async ({ page, history }) => {
  const session = history.save("检查输入", "已返回检查报告")
  const result = {
    meshes: [{ name: "测试模型", triangles: 42 }],
    stderr: { note: "非命令字段" }, exit_code: 1, truncated: true, report: "x".repeat(500),
  }
  const task: BackgroundTask = {
    id: crypto.randomUUID(), kind: "test.inspect", description: "检查模型", command: "", state: "failed",
    created: 1, queued: false, started: 2, admitted: null, cancel_requested: false, result,
  }
  session.turns[0].tasks = [task]
  await page.route("**/tasks/*/logs?*", route => route.fulfill({ json: {
    truncated: false, entries: [{ seq: 1, stream: "progress", content: "检查已结束" }],
  } }))
  await page.goto("/")
  await page.getByRole("link", { name: session.title, exact: true }).click()
  await page.getByRole("button", { name: /检查模型.*执行失败/ }).click()
  const detail = page.getByRole("complementary", { name: "任务详情" })
  await expect(detail.getByText("test.inspect")).toBeVisible()
  await expect(detail.getByRole("heading", { name: "命令" })).toHaveCount(0)
  await expect(detail.getByText(/退出码|输出已截断|暂无输出/)).toHaveCount(0)
  await expect(detail.getByLabel("任务结果")).toHaveJSProperty("textContent", JSON.stringify(result, null, 2))
  await expect(detail.getByLabel("任务日志")).toHaveText("检查已结束")
  await detail.getByRole("separator").press("Home")
  expect(await detail.getByLabel("任务结果").evaluate(el => el.scrollWidth > el.clientWidth)).toBe(true)
  expect(await detail.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
})

test("shows MCP progress and distinguishes delivery failures from execution failures", async ({ page, history }) => {
  const session = history.save("本机任务", "任务已提交")
  const task: BackgroundTask = {
    id: crypto.randomUUID(), kind: "mcp.demo.work", execution_environment: "windows",
    description: "处理素材", command: "", state: "running", created: 1, queued: false,
    admitted: 2, started: 2, cancel_requested: false, result: null,
    progress: 42, stage: { name: "检查", completed: 2, total: 5 },
  }
  session.turns[0].tasks = [task, {
    ...task, id: crypto.randomUUID(), state: "failed", description: "导出模型",
    result: { error_type: "delivery", message: "程序已完成，结果文件交付失败。", execution_completed: true },
  }]
  await page.route("**/tasks/*/logs?*", route => route.fulfill({ json: { entries: [], truncated: false } }))
  await page.goto("/c/" + session.session_id)
  await expect(page.getByRole("button", { name: /处理素材.*运行中 42%/ })).toBeVisible()
  await page.getByRole("button", { name: /当前聊天任务/ }).click()
  const panel = page.getByRole("dialog", { name: "当前聊天任务" })
  await panel.getByRole("button", { name: /处理素材.*检查 · 2\/5.*42%/ }).click()
  const detail = page.getByRole("complementary", { name: "任务详情" })
  await expect(detail.getByRole("progressbar", { name: "任务进度" })).toHaveAttribute("value", "42")
  await expect(detail.getByText("检查 · 2/5")).toBeVisible()
  await expect(detail.getByRole("heading", { name: "MCP 工具" })).toBeVisible()
  await expect(detail.getByText("demo / work")).toBeVisible()
  await page.getByRole("button", { name: /导出模型.*交付失败/ }).click()
  await expect(detail.getByText("程序已完成，结果文件交付失败。")).toBeVisible()
  await expect(detail.getByRole("progressbar")).toHaveCount(0)
})

test("keeps background tasks between their introduction and the foreground fallback", async ({ page, history }) => {
  const session = history.save("测试长任务", "最终回复")
  const turn = session.turns[0]
  turn.tasks = [15, 30, 40].map(n => ({ id: String(n), description: "后台循环 " + n, command: "echo " + n,
    state: "failed", queued: false, created: 1, started: null, admitted: null, cancel_requested: false,
    result: { stderr: "沙箱节点缺少后台任务提交接口（HTTP 404）", phase: "submit" } }))
  turn.executions = [{ id: "foreground", command: "echo test", description: "前台循环", status: "completed",
    preamble: "原来的合并文字", stdout: "", stderr: "", exit_code: 0, truncated: false }]
  turn.activity = [...turn.tasks.map((t, index) => ({ kind: "task" as const, id: t.id, preamble: index ? "" : "先提交三项任务" })),
    { kind: "command", id: "foreground", preamble: "后台提交失败，改用前台" }]
  await page.goto("/")
  await page.getByRole("link", { name: session.title, exact: true }).click()
  for (let view = 0; view < 2; view++) {
    await expect(page.locator(".command-list > li")).toHaveCount(4)
    await expect(page.locator(".command-list > li").nth(0)).toContainText(/先提交三项任务.*后台循环 15/s)
    await expect(page.locator(".command-list > li").nth(1)).toContainText("后台循环 30")
    await expect(page.locator(".command-list > li").nth(2)).toContainText("后台循环 40")
    await expect(page.locator(".command-list > li").nth(3)).toContainText(/后台提交失败，改用前台.*前台循环/s)
    await expect(page.getByText("原来的合并文字")).toHaveCount(0)
    await page.locator(".command-list .task-activity-link").first().click()
    await expect(page.getByRole("complementary", { name: "任务详情" })).toContainText("HTTP 404")
    if (!view) await page.reload()
  }
})

test("restores task details, follows log cursors and cancels without blocking the composer", async ({ page, history }) => {
  const session = history.save("生成预览", "已提交")
  const task = { id: crypto.randomUUID(), description: "生成角色预览", command: "render preview",
    state: "running" as const, created: 1, queued: true, admitted: 2, started: 3, result: null, cancel_requested: false }
  session.turns[0].tasks = [task]
  session.turns.push({ ...session.turns[0], id: crypto.randomUUID(), task_update: true,
    user: "根据后台任务继续处理", assistant: "", status: "streaming", tasks: [] })
  const after: string[] = []
  await page.route("**/tasks/*/logs?*", route => {
    const cursor = new URL(route.request().url()).searchParams.get("after")!
    after.push(cursor)
    return route.fulfill({ json: { truncated: cursor === "0",
      entries: cursor === "0" ? [{ seq: 128, at: 4, stream: "stderr", content: "帧 32\n" }] : [] } })
  })
  const cancel = page.waitForRequest(req => req.url().endsWith("/tasks/" + task.id) && req.method() === "DELETE")
  await page.route("**/tasks/" + task.id, route => route.fulfill({ json: { ...task, state: "cancelled" } }))
  await page.goto("/")
  await page.getByRole("link", { name: session.title, exact: true }).click()
  await expect(page.getByRole("textbox")).toBeEditable()
  await expect(page.locator(".reply-model")).toHaveText([session.turns[0].model.name, session.turns[1].model.name + " | 任务更新"])
  await expect(page.getByText("根据后台任务继续处理")).toHaveCount(0)
  await page.getByRole("textbox").fill("进度如何？")
  const detail = page.getByRole("complementary", { name: "任务详情" })
  await page.getByRole("button", { name: /生成角色预览.*运行中/ }).click()
  await expect(detail.getByLabel("任务日志")).toHaveJSProperty("textContent", "帧 32\n")
  await expect(detail).toContainText("仅显示最近的日志")
  await expect.poll(() => after).toContain("128")
  await detail.getByRole("button", { name: "结束任务" }).click()
  const confirm = page.getByRole("alertdialog")
  await expect(confirm.getByRole("button", { name: "取消" })).toBeFocused()
  await confirm.getByRole("button", { name: "结束任务" }).click()
  await cancel
  await expect(page.getByRole("textbox")).toHaveValue("进度如何？")
})

test("opens on submission without taking focus, follows the selected task through completion", async ({ page, history }) => {
  const session = history.save("测试调度", "已提交")
  const other = history.save("另一个聊天", "你好")
  Object.assign(session, { tasks_pending: true })
  const turn = session.turns[0]
  turn.created_at = "2026-01-01T00:00:00Z"
  const task = (description: string, state: BackgroundTask["state"], created: number): BackgroundTask => ({
    id: crypto.randomUUID(), description, command: "echo " + description, state, created, queued: state === "queued",
    started: state === "running" ? created : null, admitted: state === "running" ? created : null, cancel_requested: false, result: null,
  })
  const render = task("渲染", "running", 1)
  const first = task("导出", "queued", 2)
  const second = task("压缩", "queued", 3)
  let publish!: () => void
  const submitted = new Promise<void>(resolve => { publish = resolve })
  await page.route("**/sessions/*/events", async route => {
    await submitted
    await route.fulfill({ contentType: "text/event-stream", body: "retry: 100\ndata: " + JSON.stringify({ type: "snapshot", session }) + "\n\n" })
  })
  await page.route("**/tasks/*/logs?*", route => route.fulfill({ json: {
    entries: new URL(route.request().url()).searchParams.get("after") === "0"
      ? [{ at: 5, seq: 1, stream: "stdout", content: "渲染第一帧\n" }] : [], truncated: false,
  } }))
  await page.goto("/")
  await page.getByRole("link", { name: session.title, exact: true }).click()
  const input = page.getByRole("textbox")
  await input.fill("继续写草稿")
  await expect(page.getByRole("dialog")).toHaveCount(0)
  turn.tasks = [second, render, first]
  publish()
  const panel = page.getByRole("dialog", { name: "当前聊天任务" })
  await expect(panel).toBeVisible()
  await expect(input).toBeFocused()
  await expect(page.getByRole("button", { name: "当前聊天任务，3 项未结束" })).toBeVisible()
  await expect(panel.locator(".task-name")).toHaveText(["渲染", "导出", "压缩"])
  await expect(panel.locator(".task-rows li")).toHaveText(["渲染", "导出", "压缩"])
  const renderIcon = page.locator(".task-activity-link").filter({ hasText: "渲染" }).locator(".command-icon")
  await expect(renderIcon).toHaveCSS("animation-name", "spin")
  await expect(renderIcon).toHaveCSS("animation-iteration-count", "infinite")
  await expect(page.locator(".task-activity-link").filter({ hasText: "导出" }).locator(".command-icon")).toHaveCSS("animation-name", "none")
  await panel.getByRole("button", { name: "渲染", exact: true }).click()
  await expect(panel).toHaveCount(0)
  const detail = page.getByRole("complementary", { name: "任务详情" })
  const divider = detail.getByRole("separator")
  await expect(divider).toHaveAttribute("aria-valuenow", "400")
  const grip = await divider.boundingBox()
  await page.mouse.move(grip!.x + 5, grip!.y + 75)
  await page.mouse.down()
  await page.mouse.move(grip!.x - 75, grip!.y + 75)
  await page.mouse.up()
  await expect(divider).toHaveAttribute("aria-valuenow", "480")
  await divider.press("ArrowRight")
  await expect(divider).toHaveAttribute("aria-valuenow", "464")
  const mainBox = await page.getByRole("main").boundingBox()
  const detailsBox = await detail.boundingBox()
  expect(mainBox!.x + mainBox!.width).toBeLessThanOrEqual(detailsBox!.x)
  await input.press("End")
  await page.keyboard.insertText("。")
  await expect(detail.getByText("echo 渲染")).toBeVisible()
  await expect(detail.getByLabel("任务日志")).toContainText("渲染第一帧")
  Object.assign(render, { state: "completed", result: { exit_code: 0, stdout: "渲染结束" },
    notice: { at: "2026-01-01T00:05:00Z", turn_id: null, attempt: 1, activity_index: 0, text_offset: 0 } })
  const wake = { ...turn, id: crypto.randomUUID(), tasks: [], task_update: true, created_at: "2026-01-01T00:06:00Z", assistant: "渲染文件已生成" }
  session.turns.push(wake)
  await expect(detail.getByText("退出码 0")).toBeVisible()
  await expect(detail.getByText("渲染结束")).toBeVisible()
  const renderRow = page.locator(".thread-content").getByRole("button", { name: /渲染.*已完成/ })
  await expect(renderRow).toHaveCount(1)
  await expect(renderIcon).toHaveCSS("animation-name", "none")
  await expect(page.locator(".turn").first().getByRole("button", { name: /渲染.*已完成/ })).toBeVisible()
  await expect(page.locator(".thread-content .markdown")).toHaveText(["已提交", "渲染文件已生成"])
  await detail.getByRole("button", { name: "关闭任务侧栏" }).click()
  await page.getByRole("button", { name: "当前聊天任务，2 项未结束" }).click()
  await expect(panel.getByRole("button", { name: /已结束/ })).toHaveAttribute("aria-expanded", "false")
  await panel.getByRole("button", { name: /已结束/ }).click()
  await expect(panel.getByRole("button", { name: "渲染", exact: true })).toBeVisible()
  await panel.getByRole("button", { name: "关闭任务浮窗" }).click()
  first.state = "running"
  await expect(page.locator(".task-activity-link").filter({ hasText: "导出" })).toContainText("运行中")
  await expect(panel).toHaveCount(0)
  await expect(input).toHaveValue("继续写草稿。")
  await page.reload()
  await expect(renderRow).toHaveCount(1)
  await expect(page.locator(".reply-model").last()).toHaveText(wake.model.name + " | 任务更新")
  await renderRow.click()
  await expect(detail.getByText("echo 渲染")).toBeVisible()
  await expect(divider).toHaveAttribute("aria-valuenow", "464")
  await page.getByRole("link", { name: other.title, exact: true }).click()
  await expect(detail).toHaveCount(0)
  await page.getByRole("button", { name: "当前聊天任务", exact: true }).click()
  await expect(panel.getByText("当前聊天暂无后台任务")).toBeVisible()
})

test("keeps same-name tasks distinct and in-turn text intact on mobile", async ({ page, history }) => {
  const session = history.save("手机任务", "已经准备好了🎨结果如下")
  const project = crypto.randomUUID()
  Object.assign(session, { workspace_id: project })
  await page.route("**/workspaces", route => route.fulfill({ json: [{ id: project, name: "角色项目" }] }))
  await page.route("**/tasks/*/logs?*", route => route.fulfill({ json: { entries: [], truncated: false } }))
  const turn = session.turns[0]
  turn.tasks = [0, 1].map(i => ({
    id: crypto.randomUUID(), description: "制作草图", command: "echo " + i, state: i ? "completed" : "failed", created: i + 1,
    queued: false, started: null, admitted: null, cancel_requested: false,
    result: i ? { stdout: "草图已生成", exit_code: 0 } : { phase: "submit", stderr: "节点未接收" },
    notice: { at: "2026-01-01T00:00:0" + i + "Z", turn_id: turn.id, attempt: 1, activity_index: 2, text_offset: 7 },
  }))
  await page.setViewportSize({ width: 375, height: 710 })
  await page.goto("/")
  await page.getByRole("button", { name: "打开历史侧栏" }).click()
  await page.getByRole("button", { name: "角色项目", exact: true }).click()
  await page.getByRole("link", { name: session.title, exact: true }).click()
  const files = await page.getByRole("button", { name: "查看项目文件" }).boundingBox()
  const trigger = await page.getByRole("button", { name: "当前聊天任务" }).boundingBox()
  expect(files!.y).toEqual(trigger!.y)
  expect(files!.x + files!.width).toBeLessThanOrEqual(trigger!.x)
  await expect(page.locator(".assistant-message .markdown")).toHaveText(["已经准备好了🎨结果如下"])
  const rows = page.locator(".thread-content").getByRole("button", { name: /制作草图/ })
  await expect(rows).toHaveCount(2)
  await rows.filter({ hasText: "提交失败" }).click()
  const panel = page.getByRole("complementary", { name: "任务详情" })
  await expect(panel).toHaveAttribute("data-overlay", "true")
  await expect(panel.getByText("节点未接收")).toBeVisible()
  const box = await panel.boundingBox()
  expect(box!.x).toBeGreaterThanOrEqual(0)
  expect(box!.x + box!.width).toBeLessThanOrEqual(375)
  await page.keyboard.press("Escape")
  await expect(panel).toHaveCount(0)
  await rows.filter({ hasText: "已完成" }).click()
  await expect(panel.getByText("echo 1")).toBeVisible()
  await expect(panel.getByLabel("标准输出")).toHaveText("草图已生成")
})

test("places tasks without their original turn by creation time, even without a notice", async ({ page, history }) => {
  const session = history.save("历史聊天", "稍后的回复")
  session.turns[0].created_at = new Date(3000).toISOString()
  const orphan = (description: string, created: number): BackgroundTask => ({
    id: crypto.randomUUID(), description, command: "echo " + description, created, state: "completed",
    result: { exit_code: 0, stdout: description }, queued: false, started: created, admitted: created, cancel_requested: false,
  })
  Object.assign(session, { unattached_tasks: [orphan("较晚的任务", 4), orphan("最早的任务", 1)] })
  await page.route("**/tasks/*/logs?*", route => route.fulfill({ json: { entries: [], truncated: false } }))
  await page.goto("/")
  await page.getByRole("link", { name: session.title, exact: true }).click()
  await expect(page.locator(".thread-content .task-activity-link, .thread-content .markdown")).toHaveText([
    /最早的任务.*已完成/, "稍后的回复", /较晚的任务.*已完成/,
  ])
  session.turns = []
  await page.reload()
  await expect(page.locator(".thread-content .task-activity-link")).toHaveText([/最早的任务/, /较晚的任务/])
  await page.getByRole("button", { name: /较晚的任务.*已完成/ }).click()
  await expect(page.getByRole("complementary", { name: "任务详情" }).getByText("echo 较晚的任务")).toBeVisible()
})

test("identifies an agent cancellation in the chat and task details", async ({ page, history }) => {
  const session = history.save("只保留新预览", "旧预览已取消")
  session.turns[0].tasks = [{
    id: crypto.randomUUID(), description: "渲染旧预览", command: "render old", created: 1, state: "cancelled",
    queued: false, admitted: 1, started: 2, cancel_requested: false, ended_by: "agent", result: null,
  }]
  await page.route("**/tasks/*/logs?*", route => route.fulfill({ json: { entries: [], truncated: false } }))
  await page.goto("/")
  await page.getByRole("link", { name: session.title, exact: true }).click()
  await page.getByRole("button", { name: /渲染旧预览.*已由鸽酱结束/ }).click()
  const detail = page.getByRole("complementary", { name: "任务详情" })
  await expect(detail).toContainText("已由鸽酱结束")
  await expect(detail.getByRole("button", { name: "结束任务" })).toHaveCount(0)
})

test("confirms each list action and retains hidden tasks in the conversation after reload", async ({ page, history }) => {
  const session = history.save("处理队列", "已安排")
  const job: BackgroundTask = { id: crypto.randomUUID(), description: "压缩图片", command: "zip preview",
    state: "queued", created: 1, queued: true, admitted: null, started: null, cancel_requested: false, result: null }
  session.turns[0].tasks = [job]
  let stops = 0, hides = 0
  await page.route("**/tasks/*/list-entry", route => {
    hides++
    job.list_hidden = true
    return route.fulfill({ status: 204 })
  })
  await page.route("**/tasks/" + job.id, route => {
    stops++
    Object.assign(job, { state: "cancelled", ended_by_user: true, result: { stdout: "已写入三帧" },
      notice: { at: new Date().toISOString(), turn_id: null, attempt: 1, activity_index: 0, text_offset: 0 } })
    return route.fulfill({ json: job })
  })
  await page.route("**/tasks/*/logs?*", route => route.fulfill({ json: { entries: [], truncated: false } }))
  await page.goto("/")
  await page.getByRole("link", { name: session.title, exact: true }).click()
  const trigger = page.getByRole("button", { name: /^当前聊天任务/ })
  const panel = page.getByRole("dialog", { name: "当前聊天任务" })
  const confirm = page.getByRole("alertdialog")
  await trigger.click()
  const stop = panel.getByRole("button", { name: "结束任务「压缩图片」" })
  await stop.click()
  await expect(confirm.getByRole("button", { name: "取消" })).toBeFocused()
  await expect(page.getByRole("complementary", { name: "任务详情" })).toHaveCount(0)
  await confirm.getByRole("button", { name: "取消" }).click()
  expect(stops).toBe(0)
  await stop.click()
  await confirm.getByRole("button", { name: "结束任务" }).click()
  await expect(confirm).toHaveCount(0)
  expect(stops).toBe(1)
  await panel.getByRole("button", { name: /已结束/ }).click()
  const hide = panel.getByRole("button", { name: "从列表移除「压缩图片」" })
  await hide.click()
  await confirm.getByRole("button", { name: "取消" }).click()
  expect(hides).toBe(0)
  await hide.click()
  await confirm.getByRole("button", { name: "移除" }).click()
  await expect(panel.getByText("当前聊天暂无后台任务")).toBeVisible()
  expect(hides).toBe(1)
  await page.reload()
  await trigger.click()
  await expect(panel.getByText("当前聊天暂无后台任务")).toBeVisible()
  await panel.getByRole("button", { name: "关闭任务浮窗" }).click()
  await page.getByRole("button", { name: /压缩图片.*已由你结束/ }).click()
  await expect(page.getByRole("complementary", { name: "任务详情" })).toContainText("已写入三帧")
})

test("finishing during stop confirmation preserves the natural result and requires another confirmation to hide it", async ({ page, history }) => {
  const session = history.save("检查任务", "正在导出")
  Object.assign(session, { tasks_pending: true })
  const task: BackgroundTask = { id: crypto.randomUUID(), description: "导出", command: "render", state: "running",
    created: 1, queued: false, admitted: 1, started: 1, cancel_requested: false, result: null }
  session.turns[0].tasks = [task]
  let publish!: () => void
  const finished = new Promise<void>(resolve => { publish = resolve })
  await page.route("**/sessions/*/events", async route => {
    await finished
    await route.fulfill({ contentType: "text/event-stream", body: "data: " + JSON.stringify({ type: "snapshot", session }) + "\n\n" })
  })
  const mutations: string[] = []
  page.on("request", request => { if (request.method() === "DELETE") mutations.push(request.url()) })
  await page.goto("/")
  await page.getByRole("link", { name: session.title, exact: true }).click()
  await page.getByRole("button", { name: /^当前聊天任务/ }).click()
  const panel = page.getByRole("dialog", { name: "当前聊天任务" })
  await panel.getByRole("button", { name: "结束任务「导出」" }).click()
  const confirm = page.getByRole("alertdialog")
  await expect(confirm.getByRole("button", { name: "结束任务" })).toBeVisible()
  Object.assign(task, { state: "completed", result: { exit_code: 0 } })
  Object.assign(session, { tasks_pending: false })
  publish()
  await expect(confirm).toContainText("任务已完成")
  await confirm.getByRole("button", { name: "关闭" }).click()
  await panel.getByRole("button", { name: /已结束/ }).click()
  await panel.getByRole("button", { name: "从列表移除「导出」" }).click()
  await expect(confirm.getByRole("button", { name: "移除" })).toBeVisible()
  await confirm.getByRole("button", { name: "取消" }).click()
  expect(mutations).toEqual([])
})

test("reassembles the 20-line output when numbers and newlines arrive in separate polls", async ({ page, history }) => {
  const session = history.save("循环测试", "已提交")
  session.turns[0].tasks = [{ id: crypto.randomUUID(), description: "打印数字", command: "python -u loop.py",
    state: "running", created: 1, queued: false, admitted: 2, started: 3, cancel_requested: false, result: null }]
  const lines = Array.from({ length: 20 }, (_, i) => String(i + 1))
  let release!: () => void
  const nextPoll = new Promise<void>(resolve => { release = resolve })
  await page.route("**/tasks/*/logs?*", async route => {
    const after = Number(new URL(route.request().url()).searchParams.get("after"))
    if (after > 0) await nextPoll
    const parts = after === 0 ? [lines.slice(0, 5).join("\n") + "\n", "6"]
      : after === 2 ? ["\n", lines.slice(6).join("\n"), "\n"] : []
    await route.fulfill({ json: { truncated: false,
      entries: parts.map((content, i) => ({ seq: after + i + 1, stream: "stdout", at: 10, content })) } })
  })
  await page.goto("/")
  await page.getByRole("link", { name: session.title, exact: true }).click()
  await page.getByRole("button", { name: /打印数字.*运行中/ }).click()
  const output = page.getByLabel("任务日志")
  try {
    await expect(output).toHaveJSProperty("textContent", lines.slice(0, 6).join("\n"))
  } finally { release() }
  await expect(output).toHaveJSProperty("textContent", lines.join("\n") + "\n")
  await expect(output).toHaveCSS("white-space", "pre")
})

test("keeps lifecycle events on separate rows and preserves original mixed output and stored results", async ({ page, history }) => {
  const command = 'python -c "\n  print(1)\n"'
  const session = history.save("查看输出", "已完成")
  const chunks = [
    { stream: "stdout", content: "\n  开头" }, { stream: "stderr", content: "\r\n\n" },
    { stream: "stdout", content: "\t第二行  " }, { stream: "stderr", content: "结尾" },
  ]
  const result = { stdout: "\n  开头\t第二行  ", stderr: "\r\n\n结尾", exit_code: 0 }
  session.turns[0].tasks = [{ id: crypto.randomUUID(), kind: "shell", command, description: "检查格式", state: "completed",
    created: 1, queued: true, queued_at: 2, admitted: 3, started: 4, cancel_requested: false, result,
    notice: { at: new Date(5000).toISOString(), turn_id: null, attempt: 1, activity_index: 0, text_offset: 0 } }]
  let hasLogs = true
  await page.route("**/tasks/*/logs?*", route => route.fulfill({ json: { truncated: false,
    entries: hasLogs ? chunks.map((chunk, i) => ({ ...chunk, seq: i + 1, at: 10 })) : [] } }))
  await page.goto("/")
  await page.getByRole("link", { name: session.title, exact: true }).click()
  const open = page.getByRole("button", { name: /检查格式.*已完成/ })
  await open.click()
  const detail = page.getByRole("complementary", { name: "任务详情" })
  const output = detail.getByLabel("任务日志")
  await expect(output).toHaveJSProperty("textContent", "\n  开头\r\n\n\t第二行  结尾")
  await expect(detail.locator(".task-command")).toHaveJSProperty("textContent", command)
  await expect(detail.locator(".task-log")).toHaveCount(1)
  const historyBox = detail.getByRole("list", { name: "执行记录" })
  const events = historyBox.getByRole("listitem")
  await expect(events).toHaveText([/创建$/, /排队$/, /已提交$/, /开始执行$/, /已完成$/, "退出码 0"])
  for (const key of ["Home", "End"]) {
    await detail.getByRole("separator").press(key)
    const heading = (await detail.getByRole("heading", { name: "执行记录" }).boundingBox())!
    expect(heading.x).toBe((await detail.getByRole("heading", { name: "命令" }).boundingBox())!.x)
    await expect(historyBox).toHaveCSS("border-top-width", "1px")
    expect(heading.y + heading.height).toBeLessThan((await historyBox.boundingBox())!.y)
    const boxes = await events.evaluateAll(rows => rows.map(row => {
      const { top, bottom } = row.getBoundingClientRect()
      return { top, bottom }
    }))
    for (let i = 1; i < boxes.length; i++) expect(boxes[i].top).toBeGreaterThanOrEqual(boxes[i - 1].bottom)
    expect((await output.boundingBox())!.y).toBeGreaterThan(boxes.at(-1)!.bottom)
  }
  hasLogs = false
  await page.reload()
  await open.click()
  await expect(detail.getByLabel("标准输出")).toHaveJSProperty("textContent", result.stdout)
  await expect(detail.getByLabel("标准错误")).toHaveJSProperty("textContent", result.stderr)
})

