import { expect } from "@playwright/test"
import { test } from "./chat-fixture"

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

