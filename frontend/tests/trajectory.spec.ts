import { expect } from "@playwright/test"
import { test, sessionId } from "./chat-fixture"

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
    const model = { ...context, id: "b", kind: "model", label: "deepseek-flash", status: "running",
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
    const call = panel.getByRole("button", { name: /deepseek-flash/ })
    const collapseAll = panel.getByRole("button", { name: "全部收起" })
    const close = panel.getByRole("button", { name: "关闭对话轨迹" })
    await expect(panel).toBeFocused()
    await expect(collapseAll).toBeDisabled()
    expect((await collapseAll.boundingBox())!.x).toBeLessThan((await close.boundingBox())!.x)
    if (project) expect((await panel.boundingBox())!.width).toBe(390)
    await expect(call).toContainText("进行中")
    expect(detailReads).toBe(0)
    await call.click()
    await expect(panel.getByText(/"role": "tool"/)).toContainText("文件正文")
    const contextLink = panel.getByRole("button", { name: "系统指令", exact: true })
    const contextRow = panel.getByRole("button", { name: /系统指令.*上下文注入/ })
    await contextLink.click()
    await expect(contextRow).toBeFocused()
    await expect(panel.getByText("你是测试模型。")).toBeVisible()
    await expect(call).toHaveAttribute("aria-expanded", "true")
    finish()
    await expect(call).toContainText("已完成")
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
    await expect(panel.getByText(/"role": "tool"/)).toHaveCount(0)
    await page.keyboard.press("Escape")
    await expect(panel).toBeHidden()
    await expect(trigger).toBeFocused()
  })
}
