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
    return route.fulfill({ status: 202, json: session })
  }
}

const test = base.extend<{ history: History }>({
  history: [async ({ context }, use) => {
    const history = new History()
    await context.route(turnRoute, route => route.abort())
    await context.route("**/models", route => route.fulfill({ json: catalog }))
    await context.route("**/sessions", route => {
      const sessions = [...history.sessions.values()].sort((a, b) => b.updated_at.localeCompare(a.updated_at))
      return route.fulfill({ json: { sessions: sessions.map(({ turns, ...summary }) => summary) } })
    })
    await context.route("**/sessions/*", route => {
      const session = history.sessions.get(new URL(route.request().url()).pathname.split("/").pop()!)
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

test("switches models in a restored conversation and remembers the choice for new chats", async ({ page, history }) => {
  const requests: unknown[] = []
  await page.route(turnRoute, async route => {
    requests.push(route.request().postDataJSON())
    await history.reply(route, "**小夏**")
  })
  await page.goto("/")
  const input = page.getByRole("textbox", { name: "消息" })
  const home = page.getByRole("banner").getByRole("link", { name: "返回主页" })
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
  await page.getByRole("banner").getByRole("link", { name: "返回主页" }).click()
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
  const trigger = page.getByRole("button", { name: "打开历史侧栏" })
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
  await page.getByRole("banner").getByRole("link", { name: "返回主页" }).click()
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
