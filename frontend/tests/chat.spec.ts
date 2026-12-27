import { expect, type Page } from "@playwright/test"
import { test, chooseModel, flash, pro, turnRoute, sessionFrom } from "./chat-fixture"

async function openDeleteDialog(page: Page, title: string) {
  const options = page.getByRole("group", { name: title, exact: true }).getByRole("button", { name: "对话选项" })
  await options.focus()
  await options.click()
  await page.getByRole("menuitem", { name: "删除对话" }).click()
  const dialog = page.getByRole("alertdialog", { name: "删除对话？" })
  await expect(dialog).toHaveAccessibleDescription(`将永久删除「${title}」及这段对话在本机和云端的文件，包括上传原件。`)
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
  await page.getByRole("link", { name: session.title, exact: true }).click()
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
  await expect(page.getByRole("link", { name: "等待首条回执", exact: true })).toHaveCount(0)
  await expect(page.getByText("迟到的回答")).toHaveCount(0)
  expect(await page.evaluate(() => JSON.parse(sessionStorage.getItem("moegal.chat.v4.tester")!).outbox)).toEqual({})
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
  await page.getByRole("link", { name: kept.title, exact: true }).click()
  const draft = page.getByRole("textbox", { name: "消息" })
  await draft.fill("留着的草稿")
  const other = await context.newPage()
  await other.goto("/")
  await other.getByRole("textbox", { name: "消息" }).fill("新对话草稿")
  await other.getByRole("link", { name: target.title, exact: true }).click()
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
  await expect(page.getByRole("link", { name: target.title, exact: true })).toHaveCount(0)
  await expect(page.getByRole("link", { name: kept.title, exact: true })).toHaveAttribute("aria-current", "page")
  await expect(draft).toHaveValue("留着的草稿")
  await expect(page.locator(".markdown")).toHaveText("保留的回答")
  await expect(other.getByRole("heading", { name: "今天想聊些什么？" })).toBeVisible()
  await expect(other.getByRole("textbox", { name: "消息" })).toHaveValue("新对话草稿")
  await expect(other.getByRole("link", { name: target.title, exact: true })).toHaveCount(0)
  expect(await other.evaluate(() => JSON.parse(sessionStorage.getItem("moegal.chat.v4.tester")!).drafts)).not.toHaveProperty(target.session_id)
  await other.reload()
  await expect(other.getByRole("link", { name: kept.title, exact: true })).toBeVisible()
  await expect(other.getByRole("link", { name: target.title, exact: true })).toHaveCount(0)
  expect(deletes).toBe(2)
  await expect(notice).toBeHidden({ timeout: 5000 })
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
  await expect(page.getByRole("heading", { name: "找不到这段聊天" })).toBeVisible()
  await expect(page.locator(".markdown")).toHaveCount(0)
  await page.reload()
  await expect(page.getByRole("heading", { name: "找不到这段聊天" })).toBeVisible()
  await expect(page.locator(".markdown")).toHaveCount(0)
  await page.getByRole("link", { name: "返回首页" }).click()
  await expect(input).toBeEditable()
  await expect(input).toHaveValue("")
})

test("retries the original submission after a lost receipt while retaining a newer draft", async ({ page, history }) => {
  const session = history.save("原来的会话", "第一轮")
  const calls: string[] = []
  let release!: () => void
  const hold = new Promise<void>(resolve => { release = resolve })
  await page.route(turnRoute, async route => {
    calls.push(route.request().url())
    expect(route.request().postDataJSON().message).toBe("发送的原文")
    if (calls.length === 1) {
      await hold
      return route.abort()
    }
    await history.reply(route, "已回答")
  })
  await page.goto("/")
  await page.getByRole("link", { name: session.title }).click()
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("发送的原文")
  await input.press("Enter")
  await expect.poll(() => calls.length).toBe(1)
  await input.fill("接着写的草稿")
  release()
  await page.getByRole("alert").getByRole("button", { name: "重试" }).click()
  await expect(page.locator(".markdown").last()).toHaveText("已回答")
  await expect(input).toHaveValue("接着写的草稿")
  expect(calls).toEqual([calls[0], calls[0]])
})

test("keeps the current draft if a queued message starts before undo reaches the server", async ({ page, history }) => {
  const session = history.save("排队的会话", "正在处理")
  const item = { id: crypto.randomUUID(), user: "排队的问题", model: session.turns[0].model }
  session.turns[0].status = "streaming"
  Object.assign(session, { queued_messages: [item] })
  await page.route("**/queued-messages/" + item.id, route => {
    Object.assign(session, { queued_messages: [] })
    session.turns[0].status = "completed"
    session.turns.push({ ...item, assistant: "已回答", status: "completed" })
    return route.fulfill({ status: 409, json: { detail: "消息已开始处理。" } })
  })
  await page.goto("/")
  await page.getByRole("link", { name: session.title }).click()
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("自己正在写的内容")
  await page.getByRole("button", { name: "撤销" }).click()
  await expect(page.getByRole("alert")).toHaveText("消息已开始处理。")
  await expect(input).toHaveValue("自己正在写的内容")
  await expect(page.getByRole("list", { name: "待发送消息" })).toHaveCount(0)
  await expect(page.locator(".markdown").last()).toHaveText("已回答")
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
  const oldChat = page.getByRole("link", { name: "慢请求", exact: true })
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
    expect(route.request().postDataJSON()).toEqual({ message: turn.user, model: pro.id, create_session: false, attempt: 2, timezone: expect.any(String) })
    Object.assign(turn, { assistant: "完整的新回复。", model: pro, status: "completed", attempt: 2, error: null })
    return route.fulfill({ status: 202, json: session })
  })
  await page.goto("/")
  await page.getByRole("link", { name: session.title }).click()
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

test("opening the root URL starts a new chat even with a saved conversation draft", async ({ page, history }) => {
  const session = history.save("你好", "你好呀", pro)
  await page.goto("/c/" + session.session_id)
  await expect(page.locator(".markdown")).toHaveText("你好呀")
  await page.getByRole("textbox", { name: "消息" }).fill("继续")
  await page.goto("/")
  await expect(page.getByRole("heading", { name: "今天想聊些什么？" })).toBeVisible()
  await expect(page.locator(".markdown")).toHaveCount(0)
  await expect(page.getByRole("textbox", { name: "消息" })).toHaveValue("")
  await expect(page.getByRole("button", { name: `选择模型，当前为 ${flash.name}` })).toBeVisible()
})

test("keeps the desktop sidebar toggle in place and shows new chat inside the expanded panel", async ({ page, history }) => {
  const project = { id: crypto.randomUUID(), name: "分镜项目" }
  await page.route("**/workspaces", route => route.fulfill({ json: [project] }))
  const chat = history.save("角色设计", "她叫小夏。")
  await page.setViewportSize({ width: 768, height: 800 })
  await page.goto("/c/" + chat.session_id)
  const rail = page.locator(".sidebar-rail")
  const toggle = rail.getByRole("button", { name: /^(展开|折叠)历史侧栏$/ })
  const mobileTrigger = page.getByRole("button", { name: "打开历史侧栏" })
  const nav = page.getByRole("navigation", { name: "聊天导航" })
  const newChat = page.getByRole("button", { name: "新对话", exact: true })
  const projectButton = nav.getByRole("button", { name: project.name, exact: true })
  const input = page.getByRole("textbox", { name: "消息" })

  await expect(toggle).toHaveAccessibleName("折叠历史侧栏")
  await expect(toggle).toHaveAttribute("aria-expanded", "true")
  await expect(mobileTrigger).toBeHidden()
  await expect(nav.getByRole("button", { name: "新对话", exact: true })).toBeVisible()
  await projectButton.click()
  await input.fill("下一幕的草稿")
  const position = await toggle.boundingBox()
  await toggle.press("Enter")
  await expect(toggle).toBeFocused()
  await expect(toggle).toHaveAccessibleName("展开历史侧栏")
  await expect(toggle).toHaveAttribute("aria-expanded", "false")
  expect(await toggle.boundingBox()).toEqual(position)
  await expect(rail.getByRole("button")).toHaveCount(2)
  await expect(nav).toBeHidden()
  await expect(newChat).toBeHidden()
  await expect(page.getByRole("button", { name: "搜索对话" })).toHaveCount(0)

  await toggle.press("Space")
  await expect(toggle).toBeFocused()
  await expect(projectButton).toHaveAttribute("aria-expanded", "true")
  await expect(nav.getByRole("link", { name: chat.title })).toHaveAttribute("aria-current", "page")
  await expect(input).toHaveValue("下一幕的草稿")
  await newChat.click()
  await expect(page.getByRole("heading", { name: "今天想聊些什么？" })).toBeVisible()

  await page.setViewportSize({ width: 767, height: 800 })
  await expect(rail).toBeHidden()
  await expect(newChat).toBeHidden()
  await mobileTrigger.click()
  const drawer = page.getByRole("dialog", { name: "聊天历史" })
  await expect(drawer.getByRole("button", { name: "新对话", exact: true })).toBeVisible()
})

test("opens the account menu from the rail and the mobile drawer", async ({ page }) => {
  await page.goto("/")
  const rail = page.locator(".sidebar-rail")
  const avatar = rail.getByRole("button", { name: "账号菜单（Tester）" })
  const logout = page.getByRole("menuitem", { name: "退出登录" })
  await expect(avatar.locator("img")).toHaveAttribute("src", "/avatars/default.svg")
  const position = await avatar.boundingBox()
  await avatar.click()
  await expect(page.getByRole("menuitem")).toHaveText(["设置", "退出登录"])
  await expect(logout).toBeVisible()
  await page.locator(".thread-title").click()
  await expect(logout).toBeHidden()

  await rail.getByRole("button", { name: "折叠历史侧栏" }).click()
  expect(await avatar.boundingBox()).toEqual(position)
  await avatar.press("Enter")
  await expect(logout).toBeVisible()
  await page.keyboard.press("Escape")
  await expect(avatar).toBeFocused()
  await avatar.click()
  await expect(logout).toBeVisible()
  await page.setViewportSize({ width: 390, height: 700 })
  await expect(logout).toBeHidden()

  await page.getByRole("button", { name: "打开历史侧栏" }).click()
  const drawer = page.getByRole("dialog", { name: "聊天历史" })
  const drawerAvatar = drawer.getByRole("button", { name: "账号菜单（Tester）" })
  await drawerAvatar.press("Enter")
  await expect(logout).toBeVisible()
  await page.keyboard.press("Escape")
  await expect(drawerAvatar).toBeFocused()
  await drawerAvatar.click()
  await page.route("**/auth/logout", route => {
    expect(route.request().method()).toBe("POST")
    return route.fulfill({ status: 204 })
  })
  await logout.click()
  await expect(page.getByRole("heading", { name: "登录", exact: true })).toBeVisible()
})

test("opens the same conversation in another tab with an independent draft", async ({ page, history }) => {
  const first = history.save("角色设计", "她叫小夏。", pro)
  first.updated_at = "2025-01-01T08:00:00Z"
  history.save("场景对白", "我们从车站写起。")
  await page.goto("/")
  const rows = page.locator(".history-row")
  await expect(rows.first()).toHaveAttribute("aria-label", "场景对白")
  await expect(page.getByRole("searchbox")).toHaveCount(0)
  await expect(rows).toHaveCount(2)
  await page.getByRole("link", { name: "角色设计" }).click()
  await expect(page.locator(".markdown")).toHaveText("她叫小夏。")
  await expect(page.getByRole("button", { name: `选择模型，当前为 ${pro.name}` })).toBeVisible()
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("她的职业是什么？")
  await page.getByRole("link", { name: "场景对白" }).click()
  await expect(page.locator(".markdown")).toHaveText("我们从车站写起。")
  await expect(input).toHaveValue("")
  await input.fill("从清晨写起")
  await page.getByRole("link", { name: "角色设计" }).click()
  await expect(input).toHaveValue("她的职业是什么？")
  await page.reload()
  await expect(input).toHaveValue("她的职业是什么？")
  await expect(page.locator(".markdown")).toHaveText("她叫小夏。")

  const popup = page.waitForEvent("popup")
  await page.evaluate(() => { window.open(location.href) })
  const otherTab = await popup
  await expect(otherTab).toHaveURL(page.url())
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
  await sidebar.getByRole("link", { name: "角色小传" }).click()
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
  await page.getByRole("link", { name: session.title }).click()
  await expect(page.locator(".markdown")).toHaveText("她会制作木偶。")
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("给她起个名")
  session.title = "木偶师角色构思"
  session.title_pending = false
  await expect(page.getByRole("link", { name: session.title })).toHaveAttribute("aria-current", "page")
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
  const original = page.getByRole("link", { name: "原来的对话" })
  await original.click()
  await expect(page.locator(".markdown")).toHaveText("第一条回复")
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("第二条")
  await input.press("Enter")
  await expect(page.getByText("正在回复")).toBeVisible()
  await page.getByRole("link", { name: "其他对话" }).click()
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
  await page.getByRole("link", { name: original.title }).click()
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
  await expect(trigger).toBeVisible()
  await expect(banner.locator(".execution-notice")).toHaveText("云端")
  await expect(banner.getByRole("button", { name: "查看本对话文件" })).toHaveCount(0)
  await expect(banner.getByRole("link")).toHaveCount(0)
  await trigger.click()
  const drawer = page.getByRole("dialog", { name: "聊天历史" })
  await expect(drawer).toBeVisible()
  await expect(drawer.getByRole("searchbox")).toHaveCount(0)
  await drawer.getByRole("link", { name: "夏天的车站" }).click()
  await expect(drawer).toBeHidden()
  await expect(page.locator(".markdown")).toHaveText("她下了火车。")
  await expect(banner.getByRole("button", { name: "查看本对话文件" })).toBeVisible()
  await expect(page.getByRole("button", { name: `选择模型，当前为 ${pro.name}` })).toBeVisible()
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("这一段再展开一些")
  await trigger.click()
  await drawer.getByRole("link", { name: "Moegal 主页" }).click()
  await expect(drawer).toBeHidden()
  await expect(page.getByRole("heading", { name: "今天想聊些什么？" })).toBeVisible()
  await expect(input).toHaveValue("")
  await trigger.click()
  await drawer.getByRole("link", { name: "夏天的车站" }).click()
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
    await drawer.getByRole("link", { name: chat.title, exact: true }).tap()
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
    await expect(drawer.getByRole("link", { name: chat.title, exact: true })).toHaveCount(0)
    const notice = page.getByRole("status").filter({ hasText: /^已删除$/ })
    await expect(page.getByText("已删除", { exact: true })).toBeHidden({ timeout: 5000 })
    await drawer.getByRole("group", { name: other.title }).getByRole("button", { name: "对话选项" }).tap()
    await page.getByRole("menuitem", { name: "删除对话" }).tap()
    await dialog.getByRole("button", { name: "删除", exact: true }).tap()
    await expect(drawer).toBeVisible()
    await expect(notice).toBeInViewport()
  })
})

test("opens a saved command result after reload", async ({ page, history }) => {
  const session = history.save("验证项目", "已执行")
  const command = "python -m pytest " + "tests/example/".repeat(12) + "test_chat.py\nexit 7"
  const description = "逐个验证工作区中的聊天测试用例并汇总失败原因"
  const stdout = "  " + "entry  ".repeat(100) + "\n" + "Collecting tests…\n".repeat(80)
  session.turns[0].executions = [
    { id: "cmd", command, description, preamble: "先检查测试用例。", status: "completed", stdout, stderr: "warning", exit_code: 7, truncated: true },
    { id: "build", command: "npm run build", preamble: "再尝试构建。", status: "failed", stdout: "", stderr: "沙箱不可用。", exit_code: null, truncated: false },
    { id: "check", command: "git status", status: "interrupted", stdout: "", stderr: "", exit_code: null, truncated: false },
  ]
  await page.goto("/")
  await page.getByRole("link", { name: session.title, exact: true }).click()
  await page.reload()
  const list = page.getByRole("list", { name: "命令执行记录" })
  const summaries = list.locator("summary")
  await expect(summaries.locator(".command-preview")).toHaveText([description, "构建项目", "查看 Git 状态"])
  await expect(summaries.locator(".command-status")).toHaveText(["退出码 7", "执行失败", "已中断"])
  await expect(page.locator(".assistant-message").locator(".markdown, .command-preview")).toHaveText([
    "先检查测试用例。", description, "再尝试构建。", "构建项目", "查看 Git 状态", "已执行",
  ])
  await expect(list.locator("details[open]")).toHaveCount(0)

  for (const width of [1280, 375]) {
    await page.setViewportSize({ width, height: 800 })
    const summary = summaries.first()
    await expect(summary).not.toContainText("python")
    await expect(summary.getByText("退出码 7")).toBeInViewport({ ratio: 1 })
    await expect(summary.locator(".command-chevron")).toBeInViewport({ ratio: 1 })
    await summary.press("Enter")
    const details = list.locator("details[open]")
    await expect(details.locator("pre").first()).toHaveText(command, { useInnerText: true })
    const output = details.locator("pre").nth(1)
    await expect(output).toBeVisible()
    expect(await output.evaluate(el => el.scrollHeight > el.clientHeight)).toBe(true)
    expect(await output.evaluate(el => el.scrollWidth > el.clientWidth)).toBe(true)
    if (width === 375) {
      const input = details.locator("pre").first()
      await expect(input).toHaveCSS("white-space", "pre-wrap")
      expect(await input.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
    }
    await expect(details.getByText("warning", { exact: true })).toBeVisible()
    await expect(details.getByText("输出已截断")).toBeVisible()
    expect(await list.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
    await summary.press("Space")
    await expect(details).toHaveCount(0)
  }
})

test("streams the next thought after the command without repeating its preamble", async ({ page, history }) => {
  const session = history.save("验证项目", "")
  const turn = session.turns[0]
  const preamble = "先运行测试。"
  turn.status = "streaming"
  turn.thinking = "检查项目。"
  turn.executions = [{ id: "cmd", command: "pytest", preamble, status: "completed",
    stdout: "8 passed", stderr: "", exit_code: 0, truncated: false }]
  turn.activity = [{ kind: "command", id: "cmd", preamble }]
  turn.timeline = [
    { kind: "thinking", text: turn.thinking }, { kind: "text", text: preamble }, { kind: "command", id: "cmd" },
  ]
  // 分步发送事件，避免关闭模拟事件流触发的重读掩盖增量更新。
  await page.addInitScript(() => {
    Object.defineProperty(window, "EventSource", { value: class {
      onmessage?: (event: MessageEvent) => void
      receive = (event: Event): void => this.onmessage?.(event as MessageEvent)
      constructor() { window.addEventListener("test:reply", this.receive) }
      close(): void { window.removeEventListener("test:reply", this.receive) }
    } })
  })
  const send = (event: object): Promise<void> => page.evaluate(data => {
    window.dispatchEvent(new MessageEvent("test:reply", { data }))
  }, JSON.stringify(event))
  await page.goto("/c/" + session.session_id)
  const reply = page.locator(".assistant-message")
  const thoughts = reply.locator(".thinking-text:visible")
  await reply.getByRole("button", { name: "思考过程" }).click()
  turn.timeline.push({ kind: "thinking", text: "查看", started_at: new Date().toISOString() })
  turn.thinking += "\n\n查看"
  await send({ type: "snapshot", session })
  await expect(thoughts).toHaveText(["检查项目。", "查看"])
  await send({ type: "thinking_delta", turn_id: turn.id, text: "结果。" })
  await expect(thoughts).toHaveText(["检查项目。", "查看结果。"])
  await send({ type: "delta", turn_id: turn.id, text: "通过。" })
  await expect(reply.locator(".thinking-toggle, .markdown, .command-preview")).toHaveText([
    "思考过程", preamble, "运行测试", "思考过程", "通过。",
  ])
  await expect(thoughts).toHaveText(["检查项目。"])
  await reply.getByRole("button", { name: "思考过程" }).last().click()
  await expect(thoughts).toHaveText(["检查项目。", "查看结果。"])
})

test("keeps a command open as its running snapshot completes", async ({ page, history }) => {
  const session = history.save("检查项目", "")
  const turn = session.turns[0]
  turn.status = "streaming"
  turn.executions = [{ id: "tests", command: "python -m pytest -q", preamble: "先运行测试。", status: "running",
    stdout: "", stderr: "", exit_code: null, truncated: false }]
  let finish!: () => void
  const completed = new Promise<void>(resolve => { finish = resolve })
  await page.route("**/sessions/*/events", async route => {
    await completed
    await route.fulfill({ contentType: "text/event-stream",
      body: "data: " + JSON.stringify({ type: "snapshot", session }) + "\n\n" })
  })
  await page.goto("/")
  await page.getByRole("link", { name: session.title, exact: true }).click()
  const row = page.getByRole("list", { name: "命令执行记录" }).locator("details")
  await row.locator("summary").getByText("运行中").click()
  await expect(row.locator("pre code")).toHaveText("python -m pytest -q")
  await expect(row.locator(".command-result")).toHaveCount(0)
  Object.assign(turn.executions[0], { status: "completed", exit_code: 0, stdout: "8 passed" })
  turn.status = "completed"
  turn.assistant = "测试通过。"
  finish()
  await expect(row.locator("summary")).toContainText("已完成")
  const result = row.locator(".command-result")
  await expect(result).toHaveCSS("border-top-width", "1px")
  await expect(result.getByText("8 passed")).toBeVisible()
  await expect(row.getByText("标准错误")).toHaveCount(0)
  await expect(page.locator(".assistant-message").locator(".markdown, summary")).toHaveText([
    "先运行测试。", "运行测试已完成", "测试通过。",
  ])
})

test("offers checkpoint continuation without requiring a command card", async ({ page, history }) => {
  const session = history.save("长任务", "")
  Object.assign(session.turns[0], { status: "failed", error: "loop_detected", resumable: true })
  await page.goto("/")
  await page.getByRole("link", { name: session.title, exact: true }).click()
  await expect(page.getByRole("alert")).toContainText("检测到重复且没有进展的操作")
  await expect(page.getByRole("button", { name: "继续回答" })).toBeVisible()
})

test("opens the original workspace listing from a short title on an interrupted legacy turn", async ({ page, history }) => {
  const intro = "我先查看工作区里的内容。"
  const session = history.save("你看看工作区有什么东西", intro)
  const turn = session.turns[0]
  const command = `ls -la /workspace && echo "---" && find /workspace -maxdepth 3 -not -path '*/.git/*' | head -100`
  turn.status = "failed"
  turn.error = "generation_failed"
  turn.executions = [{ id: "old", command, status: "completed", stdout: "README.md", stderr: "", exit_code: 0, truncated: false }]
  await page.goto("/")
  await page.getByRole("link", { name: session.title, exact: true }).click()
  await expect(page.locator(".assistant-message").locator(".markdown, summary")).toHaveText([intro, "查看工作区文件已完成"])
  await expect(page.getByRole("button", { name: "继续回答" })).toBeVisible()
  await page.getByText("查看工作区文件", { exact: true }).click()
  await expect(page.getByText(command, { exact: true })).toBeVisible()
  await expect(page.getByText("README.md", { exact: true })).toBeVisible()
  await page.route(turnRoute, route => {
    expect(route.request().postDataJSON()).toMatchObject({ message: turn.user, attempt: 2 })
    Object.assign(turn, { status: "completed", attempt: 2, error: null, assistant: "工作区里有 README.md。" })
    return route.fulfill({ status: 202, json: session })
  })
  await page.getByRole("button", { name: "继续回答" }).click()
  await expect(page.getByText("工作区里有 README.md。")).toBeVisible()
  await expect(page.getByRole("alert")).toHaveCount(0)
})
