import { expect } from "@playwright/test"
import { test, chooseModel, flash, pro, turnRoute } from "./chat-fixture"

test.use({ timezoneId: "Asia/Shanghai" })

test("groups models by supplier in OpenAI, DeepSeek, other order", async ({ page, history }) => {
  const deepseek = { id: "deepseek::shared", name: "DeepSeek · Shared", provider_id: "deepseek", provider_name: "DeepSeek" }
  const openai = { id: "openai::shared", name: "OpenAI · Shared", provider_id: "openai", provider_name: "OpenAI", supports_images: true }
  const other = { id: "other::model", name: "Other · Model", provider_id: "other", provider_name: "Other" }
  let models = [deepseek, other, openai]
  let unavailable: string[] = []
  await page.route("**/models", route => route.fulfill({ json: {
    default_model: deepseek.id, models, unavailable_providers: unavailable,
  } }))
  await page.route(turnRoute, route => {
    const body = route.request().postDataJSON()
    expect(body.model).toBe(openai.id)
    const ids = new URL(route.request().url()).pathname.split("/")
    const detail = history.save(body.message, "OpenAI reply", openai, ids[2], ids.at(-1))
    return route.fulfill({ status: 202, json: detail })
  })
  await page.goto("/")
  await page.getByRole("button", { name: `选择模型，当前为 ${deepseek.name}` }).click()
  const groups = page.locator(".model-menu [data-slot=dropdown-menu-group]")
  const labels = page.locator(".model-menu .model-provider-label")
  const separators = page.locator(".model-menu [data-slot=dropdown-menu-separator]")
  await expect(labels).toHaveText(["OpenAI", "DeepSeek", "Other"])
  await expect(separators).toHaveCount(2)
  await expect(groups.locator("[data-slot=dropdown-menu-separator]")).toHaveCount(0)
  for (const label of await labels.all()) {
    await expect(label).toHaveCSS("border-bottom-width", "0px")
    await expect(label).toHaveCSS("font-weight", "600")
  }
  await expect(page.locator(".model-menu").getByText("视觉", { exact: true })).toHaveCount(0)
  await expect(groups.nth(0).getByRole("menuitemradio", { name: "Shared", exact: true })).toBeVisible()
  await expect(groups.nth(1).getByRole("menuitemradio", { name: "Shared", exact: true })).toHaveAttribute("aria-checked", "true")
  await groups.nth(0).getByRole("menuitemradio", { name: "Shared", exact: true }).click()
  await expect(page.getByRole("button", { name: `选择模型，当前为 ${openai.name}` })).toBeVisible()
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("切换到 OpenAI")
  await input.press("Enter")
  await expect(page.locator(".reply-model")).toHaveText(openai.name)

  models = [deepseek, other]
  unavailable = ["OpenAI"]
  await page.getByRole("button", { name: `选择模型，当前为 ${openai.name}` }).click()
  await expect(page.getByRole("alert")).toContainText("部分供应商暂时不可用：OpenAI")
  await expect(page.locator(".model-menu .model-provider-label")).toHaveText(["DeepSeek", "Other"])
  await expect(separators).toHaveCount(1)
  await page.getByRole("menuitemradio", { name: "Shared", exact: true }).click()
  await expect(page.getByRole("button", { name: `选择模型，当前为 ${deepseek.name}` })).toBeVisible()
})

test("switches models in a restored conversation and remembers the choice for new chats", async ({ page, history }) => {
  const requests: unknown[] = []
  let acceptSwitch!: () => void
  const delayed = new Promise<void>(resolve => { acceptSwitch = resolve })
  const middle = { id: "model-b", name: "模型 B" }
  await page.route("**/models", route => route.fulfill({ json: { default_model: flash.id, models: [flash, middle, pro] } }))
  await page.route(turnRoute, async route => {
    requests.push(route.request().postDataJSON())
    if (requests.length === 2) await delayed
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
  await chooseModel(page, middle.name)
  await chooseModel(page, flash.name)
  expect(requests).toHaveLength(0)
  await input.press("Enter")
  const boldNames = page.locator('.markdown [data-streamdown="strong"]')
  await expect(boldNames).toHaveText("小夏")
  await page.reload()
  const firstPrompt = page.getByRole("main").getByText("我的角色叫小夏", { exact: true })
  await expect(firstPrompt).toBeVisible()
  const changes = page.locator(".model-change")
  await expect(changes).toHaveCount(0)
  await chooseModel(page, middle.name)
  await expect(changes).toHaveText([`模型已从 ${flash.name} 切换到 ${middle.name}`])
  await chooseModel(page, flash.name)
  await expect(changes).toHaveCount(0)
  await chooseModel(page, middle.name)
  await chooseModel(page, pro.name)
  const netSwitch = `模型已从 ${flash.name} 切换到 ${pro.name}`
  await expect(changes).toHaveText([netSwitch])
  expect(requests).toHaveLength(1)
  await input.fill("名字是？")
  await input.press("Enter")
  try {
    await expect(page.locator(".turn").last().locator(".model-change + .user-message")).toContainText("名字是？")
    await expect(changes).toHaveText([netSwitch])
    await expect(boldNames).toHaveCount(1)
  } finally {
    acceptSwitch()
  }
  await expect(boldNames).toHaveCount(2)
  await expect(page.locator(".reply-model")).toHaveText([flash.name, pro.name])
  await expect(changes).toHaveText([netSwitch])
  await expect(firstPrompt).toBeInViewport()
  await page.reload()
  await expect(page.getByRole("button", { name: `选择模型，当前为 ${pro.name}` })).toBeVisible()
  await expect(page.locator(".reply-model")).toHaveText([flash.name, pro.name])
  await expect(changes).toHaveText([netSwitch])
  await chooseModel(page, middle.name)
  await chooseModel(page, pro.name)
  await expect(changes).toHaveText([netSwitch])
  await input.fill("继续")
  await input.press("Enter")
  await expect(boldNames).toHaveCount(3)
  await expect(changes).toHaveText([netSwitch])
  await home.focus()
  await home.press("Enter")
  await expect(page.getByRole("heading", { name: "今天想聊些什么？" })).toBeVisible()
  await expect(page.locator(".markdown")).toHaveCount(0)
  await expect(page.getByRole("link", { name: "我的角色叫小夏", exact: true })).toBeVisible()
  await input.fill("新的开始")
  await input.press("Enter")
  await expect(boldNames).toHaveCount(1)
  expect(requests).toEqual([
    { message: "我的角色叫小夏", model: flash.id, create_session: true, attempt: 1, timezone: "Asia/Shanghai" },
    { message: "名字是？", model: pro.id, create_session: false, attempt: 1, timezone: "Asia/Shanghai" },
    { message: "继续", model: pro.id, create_session: false, attempt: 1, timezone: "Asia/Shanghai" },
    { message: "新的开始", model: pro.id, create_session: true, attempt: 1, timezone: "Asia/Shanghai" },
  ])
})

test("keeps the switch above the question when reloading before the first token", async ({ page, history }) => {
  const session = history.save("上一条提问", "上一条回复")
  Object.assign(session, { last_reply_model: flash })
  const next = history.save("现在是什么模型", "", pro, session.session_id)
  next.turns[1].status = "streaming"
  await page.goto("/c/" + session.session_id)
  await expect(page.locator(".turn").last().locator(".model-change + .user-message")).toContainText("现在是什么模型")
  await page.reload()
  await expect(page.locator(".model-change")).toHaveText([`模型已从 ${flash.name} 切换到 ${pro.name}`])
  await expect(page.locator(".turn").last()).toContainText("正在回复")
})

test("uses the last successful reply when an older question was retried last", async ({ page, history }) => {
  const session = history.save("较早的提问", "重新生成的回复", pro)
  history.save("较晚的提问", "先完成的回复", flash, session.session_id)
  Object.assign(session, { last_reply_model: pro })
  Object.assign(session.turns[0], { attempt: 2, switched_from: flash })
  session.turns[1].switched_from = null
  await page.goto("/c/" + session.session_id)
  await expect(page.getByRole("button", { name: `选择模型，当前为 ${pro.name}` })).toBeVisible()
  await chooseModel(page, flash.name)
  await expect(page.locator(".model-change")).toHaveText([
    `模型已从 ${flash.name} 切换到 ${pro.name}`, `模型已从 ${pro.name} 切换到 ${flash.name}`,
  ])
})

test("changing the picker keeps the submitted model on a queued message", async ({ page, history }) => {
  const session = history.save("第一轮", "正在回复")
  session.turns[0].status = "streaming"
  const submitted: string[] = []
  await page.route(turnRoute, route => {
    const body = route.request().postDataJSON()
    submitted.push(body.model)
    const id = new URL(route.request().url()).pathname.split("/").pop()
    Object.assign(session, { queued_messages: [{ id, user: body.message, model: pro }] })
    return route.fulfill({ status: 202, json: session })
  })
  await page.goto("/c/" + session.session_id)
  await chooseModel(page, pro.name)
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("下一轮")
  await input.press("Enter")
  await expect(page.getByRole("list", { name: "待发送消息" })).toContainText("下一轮")
  await chooseModel(page, flash.name)
  expect(submitted).toEqual([pro.id])
  await expect(page.locator(".model-change")).toHaveCount(0)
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
  expect(requests.at(-1)).toEqual({ message: "叫什么", create_session: false, attempt: 1, model: flash.id, timezone: "Asia/Shanghai" })
})
