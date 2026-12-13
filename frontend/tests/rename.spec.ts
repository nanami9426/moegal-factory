import { expect, type Page } from "@playwright/test"
import { test } from "./chat-fixture"

async function edit(page: Page, title: string) {
  const row = page.getByRole("group", { name: title, exact: true })
  await row.hover()
  await row.getByRole("button", { name: "对话选项" }).click()
  await page.getByRole("menuitem", { name: "重命名" }).click()
  const input = page.getByRole("textbox", { name: "对话名称" })
  await expect(input).toBeFocused()
  await expect(input).toHaveValue(title)
  return input
}

test("saves inline on blur, syncs tabs and still navigates on the first click", async ({ page, history, context }) => {
  const chat = history.save("原标题", "回答")
  const next = history.save("下一条", "第二条回答")
  const other = await context.newPage()
  await other.goto("/c/" + chat.session_id)
  await expect(other.locator(".thread-title")).toHaveText("原标题")
  await page.goto("/c/" + chat.session_id)
  const input = await edit(page, chat.title)
  expect(await input.evaluate(el => (el as HTMLInputElement).selectionEnd)).toBe(3)
  await input.fill("  我的笔记  ")
  await page.getByRole("link", { name: next.title }).click()
  await expect(page.locator(".thread-title")).toHaveText(next.title)
  await expect(page.getByRole("link", { name: "我的笔记" })).toBeVisible()
  await expect(other.locator(".thread-title")).toHaveText("我的笔记")
  await page.reload()
  await expect(page.getByRole("link", { name: "我的笔记" })).toBeVisible()
})

test("cancels unchanged, blank and escaped edits, handles IME and retries an error", async ({ page, history }) => {
  const chat = history.save("原标题", "回答")
  let attempts = 0
  await page.route("**/sessions/" + chat.session_id, route => {
    if (route.request().method() === "PATCH" && ++attempts === 1) return route.fulfill({ status: 503 })
    return route.fallback()
  })
  await page.goto("/c/" + chat.session_id)
  for (const [value, key] of [["原标题", "Enter"], ["   ", "Enter"], ["不保存", "Escape"]]) {
    const input = await edit(page, "原标题")
    await input.fill(value)
    await input.press(key)
    await expect(input).toHaveCount(0)
  }
  expect(attempts).toBe(0)
  const input = await edit(page, "原标题")
  await input.fill("新标题")
  await input.dispatchEvent("keydown", { key: "Enter", isComposing: true })
  await expect(input).toBeFocused()
  await input.press("Enter")
  await expect(page.getByRole("alert")).toContainText("重命名失败")
  await expect(input).toHaveValue("新标题")
  await input.press("Enter")
  await expect(page.locator(".thread-title")).toHaveText("新标题")
  expect(attempts).toBe(2)
})

test.describe("mobile", () => {
  test.use({ viewport: { width: 390, height: 700 }, hasTouch: true, isMobile: true })
  test("tap outside saves in the drawer", async ({ page, history }) => {
    const chat = history.save("原标题", "回答")
    await page.goto("/c/" + chat.session_id)
    await page.getByRole("button", { name: "打开历史侧栏" }).tap()
    await page.getByRole("button", { name: "对话选项" }).tap()
    await page.getByRole("menuitem", { name: "重命名" }).tap()
    const input = page.getByRole("textbox", { name: "对话名称" })
    await expect(input).toBeFocused()
    await input.fill("移动端改名")
    await page.getByRole("button", { name: "关闭历史侧栏" }).tap()
    await expect(page.locator(".thread-title")).toHaveText("移动端改名")
  })
})
