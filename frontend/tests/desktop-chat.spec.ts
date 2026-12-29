import { expect, type Locator, type Page } from "@playwright/test"
import { test } from "./chat-fixture"

async function desktop(page: Page) {
  await page.addInitScript(() => {
    Object.defineProperty(window, "isTauri", { value: true })
    Object.defineProperty(navigator.clipboard, "writeText", {
      configurable: true, value: async (text: string) => { sessionStorage.setItem("test.copy", text) },
    })
  })
}

const copied = (page: Page) => page.evaluate(() => sessionStorage.getItem("test.copy"))

async function choose(target: Locator, name: string) {
  await target.click({ button: "right" })
  await target.page().getByRole("menuitem", { name, exact: true }).click()
}

async function suppressed(target: Locator) {
  return target.evaluate(element => !element.dispatchEvent(
    new MouseEvent("contextmenu", { bubbles: true, cancelable: true, button: 2 }),
  ))
}

test("only desktop suppresses background menus, never the composer or an editor", async ({ page, history }) => {
  const chat = history.save("测试提问", "普通回答")
  await page.goto("/c/" + chat.session_id)
  const msg = page.locator(".user-bubble")
  const input = page.getByRole("textbox", { name: "消息" })
  const blank = page.locator(".masthead")
  expect(await suppressed(msg)).toBe(false)
  expect(await suppressed(input)).toBe(false)
  expect(await suppressed(blank)).toBe(false)
  await expect(page.getByRole("menu")).toHaveCount(0)

  await desktop(page)
  await page.reload()
  expect(await suppressed(blank)).toBe(true)
  expect(await suppressed(input)).toBe(false)
  await expect(page.getByRole("menu")).toHaveCount(0)
  await choose(page.getByRole("link", { name: chat.title }), "重命名")
  const editor = page.getByRole("textbox", { name: "对话名称" })
  expect(await suppressed(editor)).toBe(false)
  await expect(page.getByRole("menu")).toHaveCount(0)
})

test("message actions distinguish Markdown from visible text and preserve an unsent draft", async ({ page, history }) => {
  await desktop(page)
  const chat = history.save("原始提问\n第二行", "使用 **原画** 和 `参考图`。")
  chat.turns[0].thinking = "内部思考"
  await page.route("**/trajectory", route => route.fulfill({ json: { items: [], before: null, cursor: 0 } }))
  await page.route("**/trajectory/events?**", route => route.fulfill({ contentType: "text/event-stream", body: "" }))
  await page.goto("/c/" + chat.session_id)
  const input = page.getByRole("textbox", { name: "消息" })
  const user = page.locator(".user-bubble")
  await input.fill("已经写好的草稿")
  await choose(user, "复制消息")
  await expect.poll(() => copied(page)).toBe(chat.turns[0].user)
  await choose(user, "放入输入框")
  const draft = "已经写好的草稿\n\n" + chat.turns[0].user
  await expect(input).toHaveValue(draft)
  await expect(input).toBeFocused()
  await page.getByRole("button", { name: "思考过程" }).click()
  const paragraph = page.locator(".markdown p")
  await choose(paragraph, "复制回答")
  await expect.poll(() => copied(page)).toBe("使用 原画 和 参考图。")
  await choose(paragraph, "复制 Markdown")
  await expect.poll(() => copied(page)).toBe(chat.turns[0].assistant)
  await choose(paragraph, "查看对话轨迹")
  const panel = page.getByRole("complementary", { name: "对话轨迹" })
  await expect(panel).toBeVisible()
  await page.getByRole("button", { name: "关闭对话轨迹" }).click()
  await page.reload()
  await expect(input).toHaveValue(draft)
  expect(chat.turns).toHaveLength(1)
})

test("right-clicking a selection takes priority over the reply and keeps the selected text after focus changes", async ({ page, history }) => {
  await desktop(page)
  const chat = history.save("说明一下", "这里有 `一小段文字` 值得追问。")
  await page.goto("/c/" + chat.session_id)
  const part = page.locator(".markdown code")
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("继续")
  async function select() {
    await part.evaluate(el => window.getSelection()!.selectAllChildren(el))
    await part.click({ button: "right" })
    await expect(page.getByRole("menu", { name: "所选文字" })).toBeVisible()
    await expect(page.getByRole("menuitem")).toHaveText(["复制", "引用到输入框"])
  }
  await select()
  await page.getByRole("menuitem", { name: "复制", exact: true }).click()
  await expect.poll(() => copied(page)).toBe("一小段文字")
  await select()
  await page.getByRole("menuitem", { name: "引用到输入框" }).click()
  await expect(input).toHaveValue("继续\n\n> 一小段文字\n\n")
  await expect(input).toBeFocused()
  await choose(page.locator(".user-bubble"), "复制消息")
  await expect.poll(() => copied(page)).toBe("说明一下")
})

test("code menu uses original indentation and blank lines, supports keyboard and dismisses on outside press", async ({ page, history }) => {
  await desktop(page)
  const source = "  let n = 1;\n\n  n++;\n"
  const chat = history.save("脚本", "脚本正文\n\n```js\n" + source + "```")
  await page.goto("/c/" + chat.session_id)
  const block = page.locator(".copyable-code")
  await block.click({ button: "right" })
  const menu = page.getByRole("menu", { name: "代码操作" })
  await expect(menu).toBeVisible()
  await expect(menu.getByRole("menuitem")).toHaveText(["复制代码", "引用到输入框"])
  await page.keyboard.press("ArrowDown")
  await expect(menu.getByRole("menuitem", { name: "复制代码" })).toBeFocused()
  await page.keyboard.press("Enter")
  await expect.poll(() => copied(page)).toBe(source)
  await expect(menu).toHaveCount(0)
  await choose(block, "引用到输入框")
  await expect(page.getByRole("textbox", { name: "消息" })).toHaveValue(">   let n = 1;\n> \n>   n++;\n\n")
  await block.click({ button: "right" })
  await page.mouse.click(30, 8)
  await expect(menu).toHaveCount(0)
})

test("plain answer combines text around tools and excludes code controls and thoughts", async ({ page, history }) => {
  await desktop(page)
  const question = "输出示例"
  const start = "先看 **代码**"
  const code = "  let n = 1;\n  n++;"
  const end = "```js\n" + code + "\n```\n\n已完成"
  const chat = history.save(question, start + "\n\n" + end)
  chat.turns[0].timeline = [
    { kind: "text", text: start },
    { kind: "thinking", text: "单独的思考" },
    { kind: "tool", name: "write_file" },
    { kind: "text", text: end },
  ]
  await page.goto("/c/" + chat.session_id)
  await expect(page.locator(".copyable-code")).toBeVisible()
  await page.getByRole("button", { name: "复制代码" }).click()
  await choose(page.locator(".markdown p").first(), "复制回答")
  await expect.poll(() => copied(page)).toBe("先看 代码\n\n" + code + "\n\n已完成")
  await choose(page.locator(".markdown p").last(), "复制 Markdown")
  await expect.poll(() => copied(page)).toBe(chat.turns[0].assistant)
})

test("copy errors are recoverable, and the menu stays inside a narrow viewport", async ({ page, history }) => {
  await desktop(page)
  const chat = history.save("靠右的提问", "答复")
  await page.setViewportSize({ width: 395, height: 570 })
  await page.goto("/c/" + chat.session_id)
  const bubble = page.locator(".user-bubble")
  await page.evaluate(() => {
    const write = navigator.clipboard.writeText
    let deny = true
    Object.defineProperty(navigator.clipboard, "writeText", { value: async (text: string) => {
      if (deny) { deny = false; throw new Error("test") }
      await write(text)
    } })
  })
  await bubble.click({ button: "right" })
  const menu = page.getByRole("menu", { name: "提问操作" })
  await expect(menu).toBeVisible()
  const box = (await menu.boundingBox())!
  expect(box.x + box.width).toBeLessThanOrEqual(395)
  expect(box.x).toBeGreaterThanOrEqual(0)
  await menu.getByRole("menuitem", { name: "复制消息" }).click()
  await expect(page.getByText("复制失败，请重试")).toBeVisible()
  await choose(bubble, "复制消息")
  await expect(page.getByText("已复制", { exact: true })).toBeVisible()
})
