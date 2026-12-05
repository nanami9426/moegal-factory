import { expect } from "@playwright/test"
import { test } from "./chat-fixture"
import type { BackgroundTask } from "../src/chat/session"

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
  await page.getByRole("button", { name: session.title, exact: true }).click()
  for (let view = 0; view < 2; view++) {
    await expect(page.locator(".command-list > li")).toHaveCount(4)
    await expect(page.locator(".command-list > li").nth(0)).toContainText(/先提交三项任务.*后台循环 15/s)
    await expect(page.locator(".command-list > li").nth(1)).toContainText("后台循环 30")
    await expect(page.locator(".command-list > li").nth(2)).toContainText("后台循环 40")
    await expect(page.locator(".command-list > li").nth(3)).toContainText(/后台提交失败，改用前台.*前台循环/s)
    await expect(page.getByText("原来的合并文字")).toHaveCount(0)
    await page.locator(".command-list summary").first().click()
    await expect(page.locator(".command-list > li").first()).toContainText("HTTP 404")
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
  await page.getByRole("button", { name: session.title, exact: true }).click()
  await expect(page.getByRole("textbox")).toBeEditable()
  await expect(page.getByText("根据后台任务继续处理")).toHaveCount(0)
  await page.getByRole("textbox").fill("进度如何？")
  const card = page.locator("details", { hasText: task.description })
  await card.locator("summary").click()
  await expect(card).toContainText("帧 32")
  await expect(card).toContainText("仅显示最近的日志")
  await expect.poll(() => after).toContain("128")
  await card.getByRole("button", { name: "取消任务" }).click()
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
  await page.getByRole("button", { name: session.title, exact: true }).click()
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
  await panel.getByRole("button", { name: /渲染.*运行中/ }).click()
  const detail = page.getByRole("dialog", { name: "任务详情" })
  await expect(detail.getByText("echo 渲染")).toBeVisible()
  await expect(detail.getByLabel("任务日志")).toContainText("渲染第一帧")
  Object.assign(render, { state: "completed", result: { exit_code: 0, stdout: "渲染结束" },
    notice: { at: "2026-01-01T00:05:00Z", turn_id: null, attempt: 1, activity_index: 0, text_offset: 0 } })
  const wake = { ...turn, id: crypto.randomUUID(), tasks: [], task_update: true, created_at: "2026-01-01T00:06:00Z", assistant: "渲染文件已生成" }
  session.turns.push(wake)
  await expect(detail.getByText("退出码 0")).toBeVisible()
  await expect(detail.getByText("渲染结束")).toBeVisible()
  const note = page.getByRole("button", { name: "任务「渲染」已完成" })
  await expect(page.locator(".thread-content .markdown, .thread-content .task-note")).toHaveText(["已提交", "任务「渲染」已完成", "渲染文件已生成"])
  await detail.getByRole("button", { name: "返回任务列表" }).click()
  await expect(panel.getByRole("button", { name: /已结束/ })).toHaveAttribute("aria-expanded", "false")
  await panel.getByRole("button", { name: /已结束/ }).click()
  await expect(panel.getByRole("button", { name: /渲染.*已完成/ })).toBeVisible()
  await panel.getByRole("button", { name: "关闭任务浮窗" }).click()
  first.state = "running"
  await expect(page.locator("summary").filter({ hasText: "导出" })).toContainText("运行中")
  await expect(panel).toHaveCount(0)
  await expect(input).toHaveValue("继续写草稿")
  await page.reload()
  await expect(note).toHaveCount(1)
  await note.click()
  await expect(detail.getByText("echo 渲染")).toBeVisible()
  await page.getByRole("button", { name: other.title, exact: true }).click()
  await expect(detail).toHaveCount(0)
  await page.getByRole("button", { name: "当前聊天任务", exact: true }).click()
  await expect(panel.getByText("当前聊天暂无后台任务")).toBeVisible()
})

test("shows in-turn notices at their text positions and opens project task details on mobile", async ({ page, history }) => {
  const session = history.save("手机任务", "已经准备好了🎨结果如下")
  const project = crypto.randomUUID()
  Object.assign(session, { workspace_id: project })
  await page.route("**/workspaces", route => route.fulfill({ json: [{ id: project, name: "角色项目" }] }))
  const turn = session.turns[0]
  turn.tasks = ["制作草图", "生成预览"].map((description, i) => ({
    id: crypto.randomUUID(), description, command: "echo " + i, state: "failed", created: 1,
    queued: false, started: null, admitted: null, cancel_requested: false, result: { phase: "submit", stderr: "节点未接收" },
    notice: { at: "2026-01-01T00:00:0" + i + "Z", turn_id: turn.id, attempt: 1, activity_index: 2, text_offset: 7 },
  }))
  await page.setViewportSize({ width: 375, height: 710 })
  await page.goto("/")
  await page.getByRole("button", { name: "打开历史侧栏" }).click()
  await page.getByRole("button", { name: "角色项目", exact: true }).click()
  await page.getByRole("button", { name: session.title, exact: true }).click()
  const files = await page.getByRole("button", { name: "查看项目文件" }).boundingBox()
  const trigger = await page.getByRole("button", { name: "当前聊天任务" }).boundingBox()
  expect(files!.y).toEqual(trigger!.y)
  expect(files!.x + files!.width).toBeLessThanOrEqual(trigger!.x)
  await expect(page.locator(".assistant-message .markdown, .task-note")).toHaveText([
    "已经准备好了🎨", "任务「制作草图」提交失败", "任务「生成预览」提交失败", "结果如下",
  ])
  await page.getByRole("button", { name: "任务「制作草图」提交失败" }).click()
  const panel = page.getByRole("dialog", { name: "任务详情" })
  await expect(panel.getByText("节点未接收")).toBeVisible()
  const box = await panel.boundingBox()
  expect(box!.x).toBeGreaterThanOrEqual(0)
  expect(box!.x + box!.width).toBeLessThanOrEqual(375)
  await page.keyboard.press("Escape")
  await expect(panel).toHaveCount(0)
})

