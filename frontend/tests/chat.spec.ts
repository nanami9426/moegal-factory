import { expect, test as base, type Page, type Route } from "@playwright/test"
import type { SessionSummary, Turn } from "../src/use-sessions"

const sessionId = "362b3f62-52cd-4716-a76d-b1c8185f17ea"
const flash = { id: "deepseek-flash", name: "DeepSeek Flash" }
const pro = { id: "deepseek-v4-pro", name: "DeepSeek Pro" }
const catalog = { default_model: flash.id, models: [flash, pro] }
const turnRoute = "**/sessions/*/turns/*"

function sessionFrom(route: Route) {
  return new URL(route.request().url()).pathname.split("/")[2]
}

class History {
  sessions = new Map<string, SessionSummary & { turns: Turn[] }>()
  save(user: string, assistant: string, model = flash, id: string = this.sessions.size ? crypto.randomUUID() : sessionId,
       turnId: string = crypto.randomUUID()) {
    const session = this.sessions.get(id) ?? {
      session_id: id, title: user, title_pending: false, updated_at: "", turns: [],
    }
    if (!session.turns.some(turn => turn.id === turnId)) session.turns.push({ id: turnId, user, assistant, model })
    session.updated_at = new Date().toISOString()
    this.sessions.set(id, session)
    return session
  }
  reply(route: Route, answer: string) {
    const body = route.request().postDataJSON()
    const tid = new URL(route.request().url()).pathname.split("/").pop()!
    const session = this.save(body.message, answer, body.model === pro.id ? pro : flash, sessionFrom(route), tid)
    if (body.create_session) Object.assign(session, { workspace_id: body.workspace_id ?? null })
    return route.fulfill({ status: 202, json: session })
  }
}

const test = base.extend<{ history: History }>({
  history: [async ({ context }, use) => {
    await context.route("**/auth/me", route => route.fulfill({ json: { id: "tester", username: "Tester" } }))
    await context.route("**/workspaces", route => route.fulfill({ json: [] }))
    const history = new History()
    await context.route(turnRoute, route => route.abort())
    await context.route("**/models", route => route.fulfill({ json: catalog }))
    await context.route("**/sessions", route => {
      const sessions = [...history.sessions.values()].sort((a, b) => b.updated_at.localeCompare(a.updated_at))
      return route.fulfill({ json: { sessions: sessions.map(({ turns, ...summary }) => summary) } })
    })
    await context.route("**/sessions/*", route => {
      const id = sessionFrom(route)
      if (route.request().method() === "DELETE") {
        history.sessions.delete(id)
        return route.fulfill({ status: 204 })
      }
      const session = history.sessions.get(id)
      return session ? route.fulfill({ json: session })
        : route.fulfill({ status: 404, json: { detail: "会话不存在" } })
    })
    await context.route("**/sessions/*/events", route => {
      const session = history.sessions.get(sessionFrom(route))
      return route.fulfill({ contentType: "text/event-stream",
        body: "data: " + JSON.stringify({ type: "snapshot", session }) + "\n\n" })
    })
    await use(history)
  }, { auto: true }],
})

async function chooseModel(page: Page, name: string) {
  await page.getByRole("button", { name: /^选择模型/ }).click()
  await page.getByRole("menuitemradio", { name, exact: true }).click()
  await expect(page.getByRole("button", { name: `选择模型，当前为 ${name}` })).toBeVisible()
}

async function chooseProject(page: Page, name: string) {
  await page.getByRole("button", { name: /^选择项目，当前为/ }).click()
  await page.getByRole("menuitemradio", { name, exact: true }).click()
  await expect(page.getByRole("button", { name: `选择项目，当前为 ${name}` })).toBeVisible()
}

async function openDeleteDialog(page: Page, title: string) {
  const options = page.getByRole("group", { name: title, exact: true }).getByRole("button", { name: "对话选项" })
  await options.focus()
  await options.click()
  await page.getByRole("menuitem", { name: "删除对话" }).click()
  const dialog = page.getByRole("alertdialog", { name: "删除对话？" })
  await expect(dialog).toHaveAccessibleDescription(`「${title}」及其中的消息会被永久删除。`)
  return dialog
}

test("copies the sent prompt, Markdown answer, and individual code blocks with retry feedback", async ({ page, history, baseURL }) => {
  const question = "第一行\n  第二行"
  const code = "  const a = 1;\n\n  console.log(a);\n"
  const secondCode = "<section>&amp;</section>\n"
  const partial = "  最后一行只有半句  "
  const answer = ["**原始回答**", "", "```js", code + "```", "", "```html", secondCode + "```",
    "", "> ~~~", ">", "> ~~~", "", "```txt", partial].join("\n")
  const session = history.save(question, answer)
  session.title = "复制示例"
  session.turns[0].thinking = "这一段思考不应复制进正文。"
  await page.context().grantPermissions(["clipboard-read", "clipboard-write"], { origin: new URL(baseURL!).origin })
  await page.goto("/")
  await page.getByRole("button", { name: session.title, exact: true }).click()
  const clipboard = () => page.evaluate(async () => (await navigator.clipboard.readText()).replace(/\r\n/g, "\n"))
  const tooltip = page.getByRole("tooltip", { name: "复制", exact: true })
  const copyPrompt = page.getByRole("button", { name: "复制提问" })
  // Wait for the lazy Markdown renderer to finish laying out this long, auto-scrolling thread.
  await expect(page.getByRole("button", { name: "复制代码" })).toHaveCount(4)
  await copyPrompt.hover()
  await expect(tooltip).toBeVisible()
  await expect(copyPrompt).toHaveAccessibleDescription("复制")
  await copyPrompt.click()
  await expect.poll(clipboard).toBe(question)
  await page.getByRole("button", { name: "思考过程" }).click()
  const copyAnswer = page.getByRole("button", { name: "复制回答" })
  await copyAnswer.hover()
  await expect(tooltip).toBeVisible()
  await expect(copyAnswer).toHaveAccessibleDescription("复制")
  await page.evaluate(() => {
    const write = navigator.clipboard.writeText.bind(navigator.clipboard)
    let denied = true
    Object.defineProperty(navigator.clipboard, "writeText", { configurable: true, value: async (value: string) => {
      if (denied) { denied = false; throw new DOMException("Denied", "NotAllowedError") }
      await write(value)
    } })
  })
  await copyAnswer.click()
  await expect(copyAnswer).toHaveText("复制失败")
  await copyAnswer.click()
  await expect(copyAnswer).toHaveText("已复制")
  await expect.poll(clipboard).toBe(answer)
  const copyCode = page.getByRole("button", { name: "复制代码" })
  await expect(copyCode).toHaveCount(4)
  await expect(copyCode).toHaveText(["", "", "", ""])
  await copyCode.first().hover()
  await expect(tooltip).toBeVisible()
  await expect(copyCode.first()).toHaveAccessibleDescription("复制")
  await page.keyboard.press("Escape")
  await expect(tooltip).toBeHidden()
  await copyCode.first().click()
  await expect.poll(clipboard).toBe(code)
  await expect(copyCode.first()).toHaveText("已复制")
  await expect(copyCode.last()).toHaveText("")
  await copyCode.nth(1).click()
  await expect.poll(clipboard).toBe(secondCode)
  await copyCode.nth(2).click()
  await expect.poll(clipboard).toBe("\n")
  await copyCode.last().click()
  await expect.poll(clipboard).toBe(partial)
  await expect(copyCode.last()).toHaveText("", { timeout: 4000 })
})

test("deletes a provisional first turn before its receipt arrives", async ({ page, history }) => {
  let finishReply!: () => void
  const held = new Promise<void>(resolve => { finishReply = resolve })
  await page.route(turnRoute, async route => {
    const session = history.save(route.request().postDataJSON().message, "迟到的回答", flash, sessionFrom(route))
    await held
    await route.fulfill({ status: 202, json: session })
  })
  await page.goto("/")
  const draft = page.getByRole("textbox", { name: "消息" })
  await draft.fill("等待首条回执")
  const put = page.waitForRequest(req => req.method() === "PUT")
  await page.getByRole("button", { name: "发送消息" }).click()
  await put
  try {
    await expect(page.getByText("正在回复")).toBeVisible()
    const dialog = await openDeleteDialog(page, "等待首条回执")
    await dialog.getByRole("button", { name: "删除", exact: true }).click()
    await expect(page.getByRole("heading", { name: "今天想聊些什么？" })).toBeVisible()
    await expect(page.getByRole("status").filter({ hasText: "已删除" })).toBeVisible()
  } finally {
    finishReply()
  }
  await expect(page.getByRole("button", { name: "等待首条回执", exact: true })).toHaveCount(0)
  await expect(page.getByText("迟到的回答")).toHaveCount(0)
  expect(await page.evaluate(() => JSON.parse(sessionStorage.getItem("moegal.chat.v3.tester")!).outbox)).toEqual({})
  await page.reload()
  await expect(page.getByRole("heading", { name: "今天想聊些什么？" })).toBeVisible()
  expect(history.sessions.size).toBe(0)
})

test("confirms and retries deletion, syncs tabs, and ignores a late history response", async ({ page, context, history }) => {
  const target = history.save("要删除的对话", "旧回答")
  const kept = history.save("保留的对话", "保留的回答")
  let deletes = 0
  await page.route("**/sessions/" + target.session_id, async route => {
    if (route.request().method() === "DELETE" && ++deletes === 1) return route.fulfill({ status: 503 })
    await route.fallback()
  })
  await page.goto("/")
  await page.getByRole("button", { name: kept.title, exact: true }).click()
  const draft = page.getByRole("textbox", { name: "消息" })
  await draft.fill("留着的草稿")
  const other = await context.newPage()
  await other.goto("/")
  await other.getByRole("textbox", { name: "消息" }).fill("新对话草稿")
  await other.getByRole("button", { name: target.title, exact: true }).click()
  await other.getByRole("textbox", { name: "消息" }).fill("已删除对话的草稿")
  await page.bringToFront()
  let dialog = await openDeleteDialog(page, target.title)
  const notice = page.getByText("已删除", { exact: true })
  await expect(dialog.getByRole("button", { name: "取消" })).toBeFocused()
  await dialog.getByRole("button", { name: "取消" }).click()
  await expect(dialog).toBeHidden()
  await expect(notice).toHaveCount(0)
  await expect(page.getByRole("group", { name: target.title }).getByRole("button", { name: "对话选项" })).toBeFocused()
  expect(deletes).toBe(0)

  const stale = [...history.sessions.values()].map(({ turns, ...summary }) => summary)
  let finishList!: () => void
  const hold = new Promise<void>(resolve => { finishList = resolve })
  await page.route("**/sessions", async route => {
    await hold
    await route.fulfill({ json: { sessions: stale } })
  })
  const listRequest = page.waitForRequest(req => new URL(req.url()).pathname === "/sessions")
  await page.evaluate(() => window.dispatchEvent(new Event("focus")))
  await listRequest
  try {
    dialog = await openDeleteDialog(page, target.title)
    await dialog.getByRole("button", { name: "删除", exact: true }).click()
    await expect(dialog.getByRole("alert")).toHaveText("删除失败，请重试。")
    await expect(notice).toHaveCount(0)
    expect(history.sessions.has(target.session_id)).toBe(true)
    await dialog.getByRole("button", { name: "删除", exact: true }).click()
    await expect(dialog).toBeHidden()
    await expect(notice).toBeVisible()
  } finally {
    finishList()
  }
  await expect(page.getByRole("button", { name: target.title, exact: true })).toHaveCount(0)
  await expect(page.getByRole("button", { name: kept.title, exact: true })).toHaveAttribute("aria-current", "page")
  await expect(draft).toHaveValue("留着的草稿")
  await expect(page.locator(".markdown")).toHaveText("保留的回答")
  await expect(other.getByRole("heading", { name: "今天想聊些什么？" })).toBeVisible()
  await expect(other.getByRole("textbox", { name: "消息" })).toHaveValue("新对话草稿")
  await expect(other.getByRole("button", { name: target.title, exact: true })).toHaveCount(0)
  expect(await other.evaluate(() => JSON.parse(sessionStorage.getItem("moegal.chat.v3.tester")!).drafts)).not.toHaveProperty(target.session_id)
  await other.reload()
  await expect(other.getByRole("button", { name: kept.title, exact: true })).toBeVisible()
  await expect(other.getByRole("button", { name: target.title, exact: true })).toHaveCount(0)
  expect(deletes).toBe(2)
  await expect(notice).toBeHidden({ timeout: 5000 })
})

test("switches models in a restored conversation and remembers the choice for new chats", async ({ page, history }) => {
  const requests: unknown[] = []
  await page.route(turnRoute, async route => {
    requests.push(route.request().postDataJSON())
    await history.reply(route, "**小夏**")
  })
  await page.goto("/")
  const input = page.getByRole("textbox", { name: "消息" })
  const banner = page.getByRole("banner")
  await expect(banner.getByRole("link")).toHaveCount(0)
  await expect(banner.getByRole("button")).toHaveCount(0)
  const home = page.getByRole("navigation", { name: "聊天导航" }).getByRole("link", { name: "Moegal 主页" })
  await expect(page.getByRole("form", { name: "发送聊天消息" })).not.toContainText("Enter")
  await expect(page.getByRole("heading", { name: "今天想聊些什么？" })).toBeVisible()
  await expect(page.getByRole("button", { name: /^(构思角色|打磨对白|寻找灵感)$/ })).toHaveCount(0)
  await expect(home).toHaveAttribute("href", "/")
  await input.fill("我的角色叫小夏")
  await home.click()
  await expect(input).toBeFocused()
  await expect(input).toHaveValue("我的角色叫小夏")
  await page.reload()
  await expect(input).toHaveValue("我的角色叫小夏")
  await expect(page.getByRole("button", { name: `选择模型，当前为 ${flash.name}` })).toBeVisible()
  await input.press("Enter")
  const boldNames = page.locator('.markdown [data-streamdown="strong"]')
  await expect(boldNames).toHaveText("小夏")
  await page.reload()
  const firstPrompt = page.getByRole("main").getByText("我的角色叫小夏", { exact: true })
  await expect(firstPrompt).toBeVisible()
  await chooseModel(page, pro.name)
  await input.fill("名字是？")
  await input.press("Enter")
  await expect(boldNames).toHaveCount(2)
  await expect(page.locator(".reply-model")).toHaveText([flash.name, pro.name])
  await expect(firstPrompt).toBeInViewport()
  await page.reload()
  await expect(page.getByRole("button", { name: `选择模型，当前为 ${pro.name}` })).toBeVisible()
  await expect(page.locator(".reply-model")).toHaveText([flash.name, pro.name])
  await home.focus()
  await home.press("Enter")
  await expect(page.getByRole("heading", { name: "今天想聊些什么？" })).toBeVisible()
  await expect(page.locator(".markdown")).toHaveCount(0)
  await expect(page.getByRole("button", { name: "我的角色叫小夏", exact: true })).toBeVisible()
  await input.fill("新的开始")
  await input.press("Enter")
  await expect(boldNames).toHaveCount(1)
  expect(requests).toEqual([
    { message: "我的角色叫小夏", model: flash.id, create_session: true, attempt: 1 },
    { message: "名字是？", model: pro.id, create_session: false, attempt: 1 },
    { message: "新的开始", model: pro.id, create_session: true, attempt: 1 },
  ])
})

test("keeps failed text for retry and handles a session missing from the database", async ({ page, history }) => {
  const responses = [200, 502, 200, 404]
  await page.route(turnRoute, async route => {
    const status = responses.shift()!
    if (status === 200) return history.reply(route, "已收到")
    if (status === 404) history.sessions.delete(sessionFrom(route))
    await route.fulfill({ status, json: { detail: "test" } })
  })
  await page.goto("/")
  const input = page.getByRole("textbox", { name: "消息" })
  await expect(page.getByRole("button", { name: `选择模型，当前为 ${flash.name}` })).toBeVisible()
  await input.fill("第一条")
  await input.press("Enter")
  await expect(page.locator(".markdown")).toHaveText("已收到")
  await input.fill("再来一条")
  await input.press("Enter")
  await expect(page.getByRole("alert")).toContainText("重试")
  await expect(input).toHaveValue("再来一条")
  await page.getByRole("button", { name: "重试" }).click()
  await expect(page.locator(".markdown")).toHaveCount(2)
  await input.fill("继续聊")
  await input.press("Enter")
  await expect(page.getByRole("alert")).toContainText("已不存在")
  await expect(page.locator(".markdown")).toHaveCount(2)
  await page.reload()
  await expect(page.getByRole("alert")).toContainText("已不存在")
  await expect(page.locator(".markdown")).toHaveCount(0)
  await page.getByRole("alert").getByRole("button", { name: "新对话" }).click()
  await expect(input).toBeEditable()
  await expect(input).toHaveValue("")
})

test("a late reply is saved to history without disturbing a new chat or its draft", async ({ page, history }) => {
  let finish!: () => void
  const hold = new Promise<void>(resolve => { finish = resolve })
  await page.route(turnRoute, async route => {
    await hold
    await history.reply(route, "迟到的旧回复")
  })
  await page.goto("/")
  const input = page.getByRole("textbox", { name: "消息" })
  await expect(page.getByRole("button", { name: `选择模型，当前为 ${flash.name}` })).toBeVisible()
  await input.fill("慢请求")
  const sent = page.waitForRequest(request => request.method() === "PUT" && request.url().includes("/turns/"))
  await input.press("Enter")
  await sent
  await expect(page.getByRole("button", { name: "发送消息" })).toBeDisabled()
  await expect(page.getByRole("button", { name: /^选择模型/ })).toBeDisabled()
  await page.getByRole("navigation", { name: "聊天导航" }).getByRole("link", { name: "Moegal 主页" }).click()
  await input.fill("新草稿")
  finish()
  const oldChat = page.getByRole("button", { name: "慢请求", exact: true })
  await expect(oldChat).toBeVisible()
  await page.reload()
  await expect(input).toHaveValue("新草稿")
  await expect(page.getByText("迟到的旧回复")).toHaveCount(0)
  await expect(page.getByRole("heading", { name: "今天想聊些什么？" })).toBeVisible()
  await oldChat.click()
  await expect(page.locator(".markdown")).toHaveText("迟到的旧回复")
})

test("regenerates an interrupted reply in the original message and preserves the next draft", async ({ page, history }) => {
  const session = history.save("从海边写起", "开头的一段")
  const turn = session.turns[0]
  Object.assign(turn, { status: "failed", attempt: 1, error: "interrupted" })
  await page.route(turnRoute, route => {
    expect(new URL(route.request().url()).pathname).toBe("/sessions/" + session.session_id + "/turns/" + turn.id)
    expect(route.request().postDataJSON()).toEqual({ message: turn.user, model: pro.id, create_session: false, attempt: 2 })
    Object.assign(turn, { assistant: "完整的新回复。", model: pro, status: "completed", attempt: 2, error: null })
    return route.fulfill({ status: 202, json: session })
  })
  await page.goto("/")
  await page.getByRole("button", { name: session.title }).click()
  await expect(page.locator(".markdown")).toHaveText("开头的一段")
  await page.reload()
  await chooseModel(page, pro.name)
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("下一段写车站")
  await page.getByRole("button", { name: "重新生成" }).click()
  await expect(page.locator(".turn")).toHaveCount(1)
  await expect(page.locator(".markdown")).toHaveText("完整的新回复。")
  await expect(input).toHaveValue("下一段写车站")
})

test("accepts IME composition and multiline input on a narrow screen", async ({ page, history }) => {
  await page.setViewportSize({ width: 390, height: 700 })
  const requests: string[] = []
  const longCode = "```js\n" + "const longValue = '" + "x".repeat(600) + "'\n```"
  await page.route(turnRoute, async route => {
    requests.push(route.request().postDataJSON().message)
    await history.reply(route, longCode)
  })
  await page.goto("/")
  const input = page.getByRole("textbox", { name: "消息" })
  await chooseModel(page, pro.name)
  await input.fill("中文")
  await input.dispatchEvent("compositionstart")
  await input.press("Enter")
  await input.dispatchEvent("compositionend")
  await input.fill("第一行")
  await input.press("Shift+Enter")
  await input.pressSequentially("second")
  await expect(input).toHaveValue("第一行\nsecond")
  expect(requests).toEqual([])
  await page.getByRole("button", { name: "发送消息" }).click()
  await expect(page.locator(".markdown pre")).toBeVisible()
  expect(requests).toEqual(["第一行\nsecond"])
  await page.setViewportSize({ width: 390, height: 420 })
  await expect(input).toBeInViewport()
  await expect(page.getByRole("button", { name: "发送消息" })).toBeInViewport()
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390)
})

test("retries catalog failures and refreshes available choices when the menu opens", async ({ page }) => {
  let status = 502
  let options = [flash, pro]
  await page.route("**/models", route => route.fulfill({ status, json: {
    default_model: options[0]?.id ?? null, models: options,
  } }))
  await page.goto("/")
  await page.getByRole("textbox", { name: "消息" }).fill("这一句先留着")
  await expect(page.getByRole("alert")).toContainText("无法获取模型")
  await expect(page.getByRole("button", { name: "发送消息" })).toBeDisabled()
  status = 200
  options = []
  await page.getByRole("button", { name: "重新加载模型" }).click()
  await expect(page.getByRole("alert")).toContainText("没有可用的模型")
  options = [flash]
  await page.getByRole("button", { name: "重新加载模型" }).click()
  const trigger = page.getByRole("button", { name: `选择模型，当前为 ${flash.name}` })
  await expect(trigger).toBeVisible()
  options = [flash, { id: "new-id", name: "新的模型" }]
  await trigger.focus()
  await trigger.press("Enter")
  await expect(page.getByRole("menuitemradio", { name: flash.name })).toHaveAttribute("aria-checked", "true")
  await expect(page.getByRole("menuitemradio", { name: "新的模型" })).toBeVisible()
  await page.keyboard.press("End")
  await page.keyboard.press("Enter")
  await expect(page.getByRole("button", { name: "选择模型，当前为 新的模型" })).toBeFocused()
  await expect(page.getByRole("textbox", { name: "消息" })).toHaveValue("这一句先留着")
})

test("preserves a withdrawn model's messages and draft until the user picks another model", async ({ page, history }) => {
  let available = [flash, pro]
  const requests: unknown[] = []
  await page.route("**/models", route => route.fulfill({ json: { default_model: flash.id, models: available } }))
  await page.route(turnRoute, route => {
    const body = route.request().postDataJSON()
    requests.push(body)
    if (body.model === pro.id && body.message === "叫什么") {
      available = [flash]
      return route.fulfill({ status: 422, json: { detail: { code: "model_unavailable" } } })
    }
    return history.reply(route, "小夏")
  })
  await page.goto("/")
  await chooseModel(page, pro.name)
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("我的角色叫小夏")
  await input.press("Enter")
  await expect(page.locator(".reply-model")).toHaveText(pro.name)
  await input.fill("叫什么")
  await input.press("Enter")
  await expect(page.getByRole("alert")).toContainText("重新选择")
  await page.reload()
  await expect(page.getByRole("alert")).toContainText("重新选择")
  await expect(page.locator(".reply-model")).toHaveText(pro.name)
  await expect(input).toHaveValue("叫什么")
  await expect(page.getByRole("button", { name: "发送消息" })).toBeDisabled()
  await chooseModel(page, flash.name)
  await input.press("Enter")
  await expect(page.locator(".reply-model")).toHaveText([pro.name, flash.name])
  expect(requests.at(-1)).toEqual({ message: "叫什么", create_session: false, attempt: 1, model: flash.id })
})

test("starts empty when only obsolete browser history exists", async ({ page }) => {
  await page.addInitScript(id => {
    sessionStorage.setItem("moegal.chat.v1", JSON.stringify({
      sessionId: id, turns: [{ id: "older", user: "你好", assistant: "你好呀" }], draft: "继续", expired: false,
    }))
  }, sessionId)
  await page.goto("/")
  await expect(page.getByRole("heading", { name: "今天想聊些什么？" })).toBeVisible()
  await expect(page.locator(".markdown")).toHaveCount(0)
  await expect(page.getByRole("textbox", { name: "消息" })).toHaveValue("")
  await expect(page.getByRole("button", { name: `选择模型，当前为 ${flash.name}` })).toBeVisible()
})

test("reopens recent conversations, keeps drafts per conversation, and starts another tab empty", async ({ page, history }) => {
  const first = history.save("角色设计", "她叫小夏。", pro)
  first.updated_at = "2025-01-01T08:00:00Z"
  history.save("场景对白", "我们从车站写起。")
  await page.goto("/")
  const rows = page.locator(".history-row")
  await expect(rows.first()).toHaveAttribute("aria-label", "场景对白")
  await expect(page.getByRole("searchbox")).toHaveCount(0)
  await page.getByRole("button", { name: "折叠历史侧栏" }).click()
  await expect(rows).toHaveCount(0)
  await expect(page.getByRole("button", { name: "搜索对话" })).toHaveCount(0)
  await page.getByRole("button", { name: "展开历史侧栏" }).click()
  await expect(rows).toHaveCount(2)
  await page.getByRole("button", { name: "角色设计" }).click()
  await expect(page.locator(".markdown")).toHaveText("她叫小夏。")
  await expect(page.getByRole("button", { name: `选择模型，当前为 ${pro.name}` })).toBeVisible()
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("她的职业是什么？")
  await page.getByRole("button", { name: "场景对白" }).click()
  await expect(page.locator(".markdown")).toHaveText("我们从车站写起。")
  await expect(input).toHaveValue("")
  await input.fill("从清晨写起")
  await page.getByRole("button", { name: "角色设计" }).click()
  await expect(input).toHaveValue("她的职业是什么？")
  await page.reload()
  await expect(input).toHaveValue("她的职业是什么？")
  await expect(page.locator(".markdown")).toHaveText("她叫小夏。")

  const popup = page.waitForEvent("popup")
  await page.evaluate(() => { window.open(location.href) })
  const otherTab = await popup
  await expect(otherTab.getByRole("heading", { name: "今天想聊些什么？" })).toBeVisible()
  await expect(otherTab.getByRole("textbox", { name: "消息" })).toHaveValue("")
  await otherTab.getByRole("button", { name: "角色设计" }).click()
  await expect(otherTab.locator(".markdown")).toHaveText("她叫小夏。")
  await expect(otherTab.getByRole("textbox", { name: "消息" })).toHaveValue("")
})

test("can retry history and detail reads without losing a draft", async ({ page, history }) => {
  history.save("角色小传", "小夏是位船长。")
  let listDown = true
  let detailDown = true
  await page.route("**/sessions", route => listDown ? route.fulfill({ status: 503 }) : route.fallback())
  await page.route("**/sessions/*", route => detailDown ? route.fulfill({ status: 503 }) : route.fallback())
  await page.goto("/")
  const sidebar = page.getByRole("navigation", { name: "聊天导航" })
  await expect(sidebar.getByRole("status")).toContainText("历史加载失败")
  listDown = false
  await sidebar.getByRole("button", { name: "重试" }).click()
  await sidebar.getByRole("button", { name: "角色小传" }).click()
  await expect(page.getByRole("alert")).toContainText("无法读取")
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("她的航线是哪里？")
  await expect(page.getByRole("button", { name: "发送消息" })).toBeDisabled()
  detailDown = false
  await page.getByRole("alert").getByRole("button", { name: "重试" }).click()
  await expect(page.locator(".markdown")).toHaveText("小夏是位船长。")
  await expect(input).toHaveValue("她的航线是哪里？")
  await expect(page.getByRole("button", { name: "发送消息" })).toBeEnabled()
})

test("updates a pending title without changing the selected thread or its draft", async ({ page, history }) => {
  const session = history.save("我的角色是个木偶师", "她会制作木偶。")
  session.title_pending = true
  await page.goto("/")
  await page.getByRole("button", { name: session.title }).click()
  await expect(page.locator(".markdown")).toHaveText("她会制作木偶。")
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("给她起个名")
  session.title = "木偶师角色构思"
  session.title_pending = false
  await expect(page.getByRole("button", { name: session.title })).toHaveAttribute("aria-current", "page")
  await expect(page.locator(".thread-title")).toHaveText(session.title)
  await expect(input).toHaveValue("给她起个名")
})

test("reconciles a pending turn when the user switches away and comes back", async ({ page, history }) => {
  history.save("原来的对话", "第一条回复")
  history.save("其他对话", "独立回复")
  let finish!: () => void
  const hold = new Promise<void>(resolve => { finish = resolve })
  await page.route(turnRoute, async route => { await hold; await history.reply(route, "后续回复") })
  await page.goto("/")
  const original = page.getByRole("button", { name: "原来的对话" })
  await original.click()
  await expect(page.locator(".markdown")).toHaveText("第一条回复")
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("第二条")
  await input.press("Enter")
  await expect(page.getByText("正在回复")).toBeVisible()
  await page.getByRole("button", { name: "其他对话" }).click()
  await expect(page.locator(".markdown")).toHaveText("独立回复")
  await original.click()
  await expect(page.getByText("正在回复")).toBeVisible()
  finish()
  await expect(page.locator(".markdown")).toHaveText(["第一条回复", "后续回复"])
  await expect(page.locator(".turn")).toHaveCount(2)
  await expect(input).toHaveValue("")
})

test("includes a turn saved from another tab before the current reply", async ({ page, history }) => {
  const original = history.save("角色的名字", "小夏。")
  await page.route(turnRoute, route => {
    history.save("她的职业？", "船长。", pro, original.session_id)
    return history.reply(route, "她住在海边。")
  })
  await page.goto("/")
  await page.getByRole("button", { name: original.title }).click()
  await expect(page.locator(".markdown")).toHaveText("小夏。")
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("她住在哪里？")
  await input.press("Enter")
  await expect(page.locator(".markdown")).toHaveText(["小夏。", "船长。", "她住在海边。"])
  await expect(page.locator(".reply-model")).toHaveText([flash.name, pro.name, flash.name])
})

test("opens recent conversations from the mobile drawer and dismisses it", async ({ page, history }) => {
  history.save("夏天的车站", "她下了火车。", pro)
  await page.setViewportSize({ width: 390, height: 700 })
  await page.goto("/")
  const banner = page.getByRole("banner")
  const trigger = banner.getByRole("button", { name: "打开历史侧栏" })
  await expect(banner.getByRole("button")).toHaveCount(1)
  await expect(banner.getByRole("link")).toHaveCount(0)
  await trigger.click()
  const drawer = page.getByRole("dialog", { name: "聊天历史" })
  await expect(drawer).toBeVisible()
  await expect(drawer.getByRole("searchbox")).toHaveCount(0)
  await drawer.getByRole("button", { name: "夏天的车站" }).click()
  await expect(drawer).toBeHidden()
  await expect(page.locator(".markdown")).toHaveText("她下了火车。")
  await expect(page.getByRole("button", { name: `选择模型，当前为 ${pro.name}` })).toBeVisible()
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("这一段再展开一些")
  await trigger.click()
  await drawer.getByRole("link", { name: "Moegal 主页" }).click()
  await expect(drawer).toBeHidden()
  await expect(page.getByRole("heading", { name: "今天想聊些什么？" })).toBeVisible()
  await expect(input).toHaveValue("")
  await trigger.click()
  await drawer.getByRole("button", { name: "夏天的车站" }).click()
  await expect(page.locator(".markdown")).toHaveText("她下了火车。")
  await expect(input).toHaveValue("这一段再展开一些")
  await trigger.click()
  await page.keyboard.press("Escape")
  await expect(drawer).toBeHidden()
  await expect(trigger).toBeFocused()
  await trigger.click()
  await drawer.getByRole("button", { name: "新对话" }).click()
  await expect(drawer).toBeHidden()
  await expect(page.getByRole("heading", { name: "今天想聊些什么？" })).toBeVisible()
})

test.describe("on a touch screen", () => {
  test.use({ viewport: { width: 390, height: 700 }, hasTouch: true, isMobile: true })
  test("shows deletion feedback when the mobile drawer closes or stays open", async ({ page, history }) => {
    const chat = history.save("移动端对话", "准备删除")
    const other = history.save("另一段对话", "另一段回答")
    await page.goto("/")
    const trigger = page.getByRole("button", { name: "打开历史侧栏" })
    const drawer = page.getByRole("dialog", { name: "聊天历史" })
    await trigger.tap()
    await drawer.getByRole("button", { name: chat.title, exact: true }).tap()
    await expect(page.locator(".markdown")).toHaveText("准备删除")
    await trigger.tap()
    const options = drawer.getByRole("group", { name: chat.title }).getByRole("button", { name: "对话选项" })
    await expect(options).toHaveCSS("opacity", "1")
    await options.tap()
    await page.getByRole("menuitem", { name: "删除对话" }).tap()
    const dialog = page.getByRole("alertdialog", { name: "删除对话？" })
    await dialog.getByRole("button", { name: "删除", exact: true }).tap()
    await expect(drawer).toBeHidden()
    await expect(page.getByText("已删除", { exact: true })).toBeInViewport()
    await expect(page.getByRole("heading", { name: "今天想聊些什么？" })).toBeVisible()
    await trigger.tap()
    await expect(drawer.getByRole("button", { name: chat.title, exact: true })).toHaveCount(0)
    const notice = page.getByRole("status").filter({ hasText: /^已删除$/ })
    await expect(page.getByText("已删除", { exact: true })).toBeHidden({ timeout: 5000 })
    await drawer.getByRole("group", { name: other.title }).getByRole("button", { name: "对话选项" }).tap()
    await page.getByRole("menuitem", { name: "删除对话" }).tap()
    await dialog.getByRole("button", { name: "删除", exact: true }).tap()
    await expect(drawer).toBeVisible()
    await expect(notice).toBeInViewport()
  })
})

for (const mobile of [false, true]) {
  test.describe(mobile ? "mobile project navigation" : "desktop project navigation", () => {
    test.use(mobile ? { viewport: { width: 390, height: 700 }, isMobile: true, hasTouch: true } : {})

    test("groups chats and sends the current draft to the selected project", async ({ page, history }) => {
      const projects = [{ id: crypto.randomUUID(), name: "夏日" }, { id: crypto.randomUUID(), name: "冬夜" }]
      await page.route("**/workspaces", route => route.fulfill({ json: projects }))
      await page.route(turnRoute, route => history.reply(route, "已收到"))
      history.save("普通对话", "上次的回答")
      Object.assign(history.save("早期分镜", "上次的分镜"), { workspace_id: projects[0].id })
      await page.goto("/")
      const drawer = page.getByRole("dialog", { name: "聊天历史" })
      async function openNav() {
        if (mobile) await page.getByRole("button", { name: "打开历史侧栏" }).click()
      }
      const nav = page.getByRole("navigation", { name: "聊天导航" })
      const recent = nav.getByRole("region", { name: "最近" })
      const tree = nav.getByRole("region", { name: "项目" })
      const summer = tree.getByRole("button", { name: "夏日", exact: true })
      const input = page.getByRole("textbox", { name: "消息" })

      await openNav()
      await recent.getByRole("button", { name: "普通对话" }).click()
      await expect(page.locator(".markdown")).toHaveText("上次的回答")
      await openNav()
      await summer.click()
      await expect(summer).toHaveAttribute("aria-expanded", "true")
      await expect(tree.getByRole("button", { name: "早期分镜" })).toBeVisible()
      await expect(recent.getByRole("group")).toHaveCount(1)
      await expect(tree.getByRole("button", { name: "普通对话" })).toHaveCount(0)
      await expect(recent.getByRole("button", { name: "普通对话" })).toHaveAttribute("aria-current", "page")
      await tree.getByRole("button", { name: "在「冬夜」中新建聊天" }).click()
      if (mobile) await expect(drawer).toBeHidden()
      await expect(input).toBeFocused()
      await expect(page.getByRole("button", { name: "选择项目，当前为 冬夜" })).toBeVisible()
      await input.fill("下一幕的分镜")
      await chooseProject(page, "普通聊天")
      await chooseProject(page, "夏日")
      await page.reload()
      await expect(input).toHaveValue("下一幕的分镜")
      await expect(page.getByRole("button", { name: "选择项目，当前为 夏日" })).toBeVisible()
      const delivery = page.waitForRequest(request => request.method() === "PUT")
      await input.press("Enter")
      expect((await delivery).postDataJSON().workspace_id).toBe(projects[0].id)
      await expect(page.locator(".markdown")).toHaveText("已收到")
      await openNav()
      await expect(tree.getByRole("group")).toHaveCount(2)
      await expect(tree.getByRole("button", { name: "下一幕的分镜" })).toHaveAttribute("aria-current", "page")
      await expect(recent.getByRole("group")).toHaveCount(1)
      await nav.getByRole("button", { name: "新对话", exact: true }).click()
      await expect(page.getByRole("button", { name: "选择项目，当前为 普通聊天" })).toBeVisible()
    })

    test("removes the selected project through More and preserves the unsent draft", async ({ page }) => {
      const project = { id: crypto.randomUUID(), name: "夏日" }
      const other = { id: crypto.randomUUID(), name: "冬夜" }
      let attempts = 0
      let removed = false
      await page.route("**/workspaces", route => route.fulfill({ json: removed ? [other] : [project, other] }))
      await page.route("**/workspaces/" + project.id, route => {
        expect(route.request().method()).toBe("DELETE")
        if (++attempts === 1) return route.fulfill({ status: 503 })
        removed = true
        return route.fulfill({ status: 204 })
      })
      await page.goto("/")
      await chooseProject(page, project.name)
      const input = page.getByRole("textbox", { name: "消息" })
      await input.fill("待整理的草稿")
      if (mobile) await page.getByRole("button", { name: "打开历史侧栏" }).click()
      const more = page.getByRole("button", { name: "「夏日」的更多选项" })
      const newChat = page.getByRole("button", { name: "在「夏日」中新建聊天" })
      expect((await more.boundingBox())!.x).toBeLessThan((await newChat.boundingBox())!.x)
      const dialog = page.getByRole("alertdialog", { name: "移除项目？" })
      await more.click()
      await page.getByRole("menuitem", { name: "移除项目" }).click()
      await expect(dialog).toHaveAccessibleDescription("「夏日」及其所有聊天和工作区文件将被永久删除，无法恢复。")
      await expect(dialog.getByRole("button", { name: "取消" })).toBeFocused()
      await dialog.getByRole("button", { name: "取消" }).click()
      await expect(more).toBeFocused()
      expect(attempts).toBe(0)
      await more.click()
      await page.getByRole("menuitem", { name: "移除项目" }).click()
      await dialog.getByRole("button", { name: "永久删除" }).click()
      await expect(dialog.getByRole("alert")).toContainText("移除失败")
      await dialog.getByRole("button", { name: "永久删除" }).click()
      await expect(dialog).toBeHidden()
      await expect(more).toHaveCount(0)
      const drawer = page.getByRole("dialog", { name: "聊天历史" })
      if (mobile && await drawer.isVisible()) await page.keyboard.press("Escape")
      const picker = page.getByRole("button", { name: "选择项目，当前为 普通聊天" })
      await expect(input).toHaveValue("待整理的草稿")
      await picker.click()
      await expect(page.getByRole("menuitemradio", { name: "夏日" })).toHaveCount(0)
      await expect(page.getByRole("menuitemradio", { name: "冬夜" })).toBeVisible()
      expect(attempts).toBe(2)
    })

    test("cancels and retries project creation without losing the draft or focus", async ({ page }) => {
      const projects: { id: string; name: string }[] = []
      let attempts = 0
      await page.route("**/workspaces", route => {
        if (route.request().method() === "GET") return route.fulfill({ json: projects })
        if (++attempts === 1) return route.fulfill({ status: 503, json: {} })
        const project = { id: crypto.randomUUID(), name: route.request().postDataJSON().name }
        projects.push(project)
        return route.fulfill({ status: 201, json: project })
      })
      await page.goto("/")
      const input = page.getByRole("textbox", { name: "消息" })
      await input.fill("待整理的故事")
      if (mobile) await page.getByRole("button", { name: "打开历史侧栏" }).click()
      const trigger = page.getByRole("button", { name: "创建项目", exact: true })
      await trigger.click()
      const dialog = page.getByRole("dialog", { name: "创建项目" })
      const name = dialog.getByRole("textbox", { name: "项目名称" })
      await expect(name).toBeFocused()
      await page.keyboard.press("Escape")
      await expect(dialog).toBeHidden()
      await expect(trigger).toBeFocused()
      await trigger.click()
      const createButton = dialog.getByRole("button", { name: "创建", exact: true })
      await expect(createButton).toBeDisabled()
      await name.fill(" 冬夜 ")
      await createButton.click()
      await expect(dialog.getByRole("alert")).toContainText("创建失败")
      await expect(name).toHaveValue(" 冬夜 ")
      await createButton.click()
      await expect(dialog).toBeHidden()
      await expect(input).toBeFocused()
      await expect(input).toHaveValue("待整理的故事")
      await expect(page.getByRole("button", { name: "选择项目，当前为 冬夜" })).toBeVisible()
      if (mobile) await page.getByRole("button", { name: "打开历史侧栏" }).click()
      await expect(page.getByRole("button", { name: "冬夜", exact: true })).toHaveAttribute("aria-expanded", "true")
      await expect(page.getByRole("region", { name: "项目" }).getByRole("group")).toHaveCount(0)
      expect(attempts).toBe(2)
    })
  })
}

test("restores an older project draft and keeps the edited text when its destination changes", async ({ page }) => {
  const summer = { id: crypto.randomUUID(), name: "夏日" }
  const winter = { id: crypto.randomUUID(), name: "冬夜" }
  await page.route("**/workspaces", route => route.fulfill({ json: [summer, winter] }))
  await page.goto("/")
  await expect(page.getByRole("textbox", { name: "消息" })).toBeVisible()
  await page.evaluate(([summer, winter]) => {
    sessionStorage.setItem("moegal.chat.v3.tester", JSON.stringify({
      sessionId: null, workspaceId: summer, drafts: { ["project:" + summer]: "夏日旧稿", ["project:" + winter]: "冬夜旧稿" },
    }))
  }, [summer.id, winter.id])
  await page.reload()
  const input = page.getByRole("textbox", { name: "消息" })
  await expect(input).toHaveValue("夏日旧稿")
  await input.fill("修订的草稿")
  await chooseProject(page, "冬夜")
  await page.reload()
  await expect(input).toHaveValue("修订的草稿")
  await expect(page.getByRole("button", { name: "选择项目，当前为 冬夜" })).toBeVisible()
})

test("replays a pending first turn in its original project after switching projects and reloading", async ({ page, history }) => {
  const a = crypto.randomUUID()
  const b = crypto.randomUUID()
  await page.route("**/workspaces", route => route.fulfill({ json: [{ id: a, name: "项目 A" }, { id: b, name: "项目 B" }] }))
  const deliveries: { url: string; workspace: string }[] = []
  await page.route(turnRoute, route => {
    const body = route.request().postDataJSON()
    deliveries.push({ url: route.request().url(), workspace: body.workspace_id })
    if (deliveries.length === 1) return route.abort()
    const saved = history.save(body.message, "已保存", flash, sessionFrom(route), deliveries[0].url.split("/").pop()!)
    Object.assign(saved, { workspace_id: a })
    return route.fulfill({ status: 202, json: saved })
  })

  await page.goto("/")
  const input = page.getByRole("textbox", { name: "消息" })
  await chooseProject(page, "项目 A")
  await input.fill("给项目 A 的消息")
  await input.press("Enter")
  await expect(page.getByRole("alert")).toContainText("送达")
  await page.getByRole("button", { name: "在「项目 B」中新建聊天" }).click()
  await input.fill("项目 B 草稿")
  await page.reload()
  await expect.poll(() => deliveries.length).toBeGreaterThan(1)
  expect(deliveries[0].workspace).toBe(a)
  for (const delivery of deliveries) expect(delivery).toEqual(deliveries[0])
  await expect(page.getByRole("button", { name: "选择项目，当前为 项目 B" })).toBeVisible()
  await expect(input).toHaveValue("项目 B 草稿")
  await page.getByRole("button", { name: "项目 A", exact: true }).click()
  const original = page.getByRole("button", { name: "给项目 A 的消息" })
  await original.click()
  await expect(original).toHaveAttribute("aria-current", "page")
  await expect(page.locator(".markdown")).toHaveText("已保存")
})
