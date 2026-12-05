import { expect } from "@playwright/test"
import { test } from "./chat-fixture"

test("confirms the current work, preserves whitespace drafts and pauses the top toast while hovered", async ({ page, history }) => {
  const session = history.save("后台计算", "已提交")
  const turn = session.turns[0]
  turn.tasks = [{ id: "job", command: "sleep 30", description: "后台等待", state: "running",
    created: 1, queued: false, admitted: 2, started: 3, result: null, cancel_requested: false }]
  let confirmations = 0
  await page.route("**/stops/*", async route => {
    confirmations++
    const id = new URL(route.request().url()).pathname.split("/").pop()!
    const receipt = { id, outcome: "finished" }
    Object.assign(session, { last_stop: receipt })
    await route.fulfill({ json: receipt })
  })
  await page.goto("/")
  await page.getByRole("button", { name: session.title }).click()
  const input = page.getByRole("textbox", { name: "消息" })
  const stop = page.getByRole("button", { name: "中止当前聊天" })
  await input.fill("查询进度")
  await expect(page.getByRole("button", { name: "发送消息" })).toBeEnabled()
  await expect(stop).toHaveCount(0)
  await input.fill("  ")
  await input.press("Enter")
  await expect(page.getByRole("alertdialog")).toHaveCount(0)
  await stop.click()
  await expect(page.getByRole("button", { name: "取消", exact: true })).toBeFocused()
  await page.getByRole("button", { name: "取消", exact: true }).click()
  expect(confirmations).toBe(0)
  await stop.click()
  turn.tasks[0].state = "completed"
  await page.getByRole("button", { name: "确认中止" }).click()
  const toast = page.locator(".stop-toast")
  await expect(toast).toContainText("任务已正常结束")
  await toast.hover()
  const box = (await toast.boundingBox())!
  expect(box.y).toBeLessThan(30)
  expect(Math.abs(box.x + box.width / 2 - page.viewportSize()!.width / 2)).toBeLessThan(2)
  await page.waitForTimeout(1150)
  await expect(toast).toBeVisible()
  await page.mouse.move(0, 0)
  await expect(toast).toHaveCount(0, { timeout: 1800 })
  await expect(input).toHaveValue("  ")
  await expect(stop).toHaveCount(0)
  expect(confirmations).toBe(1)
})

test("stops a replacement reply that started while confirmation was open and can dismiss feedback", async ({ page, history }) => {
  const session = history.save("第一条", "已输出一部分")
  session.turns[0].status = "streaming"
  await page.goto("/")
  await page.getByRole("button", { name: session.title }).click()
  await page.getByRole("button", { name: "中止当前聊天" }).click()
  session.turns[0].status = "completed"
  const next = history.save("第二条", "新的输出", undefined, session.session_id).turns[1]
  next.status = "streaming"
  await page.route("**/stops/*", route => {
    const receipt = { id: new URL(route.request().url()).pathname.split("/").pop(), outcome: "stopped" }
    Object.assign(session, { last_stop: receipt, queued_messages: [] })
    Object.assign(next, { status: "failed", error: "user_stopped" })
    return route.fulfill({ json: receipt })
  })
  await page.getByRole("button", { name: "确认中止" }).click()
  await page.getByRole("button", { name: "关闭提示" }).click()
  await expect(page.locator(".stop-toast")).toHaveCount(0)
  await expect(page.locator(".turn").last()).toContainText("用户已中止")
  await expect(page.locator(".turn").first()).not.toContainText("用户已中止")
  await page.reload()
  await expect(page.locator(".turn").last()).toContainText("用户已中止")
})
