import { expect, test, type Page } from "@playwright/test"

const sessionId = "362b3f62-52cd-4716-a76d-b1c8185f17ea"
const flash = { id: "deepseek-flash", name: "DeepSeek Flash" }
const pro = { id: "deepseek-v4-pro", name: "DeepSeek Pro" }
const catalog = { default_model: flash.id, models: [flash, pro] }

test.beforeEach(async ({ page }) => {
  await page.route("**/chat", route => route.abort())
  await page.route("**/models", route => route.fulfill({ json: catalog }))
})

async function chooseModel(page: Page, name: string) {
  await page.getByRole("button", { name: /^选择模型/ }).click()
  await page.getByRole("menuitemradio", { name, exact: true }).click()
  await expect(page.getByRole("button", { name: `选择模型，当前为 ${name}` })).toBeVisible()
}

test("switches models in a restored conversation and remembers the choice for new chats", async ({ page }) => {
  const requests: unknown[] = []
  await page.route("**/chat", async route => {
    requests.push(route.request().postDataJSON())
    await route.fulfill({ json: { session_id: sessionId, reply: "**小夏**" } })
  })
  await page.goto("/")
  const input = page.getByRole("textbox", { name: "消息" })
  await page.getByRole("button", { name: /构思角色/ }).click()
  await expect(input).toBeFocused()
  await input.fill("我的角色叫小夏")
  await page.reload()
  await expect(input).toHaveValue("我的角色叫小夏")
  await expect(page.getByRole("button", { name: `选择模型，当前为 ${flash.name}` })).toBeVisible()
  await input.press("Enter")
  const boldNames = page.locator('.markdown [data-streamdown="strong"]')
  await expect(boldNames).toHaveText("小夏")
  await page.reload()
  await expect(page.getByText("我的角色叫小夏", { exact: true })).toBeVisible()
  await chooseModel(page, pro.name)
  await input.fill("名字是？")
  await input.press("Enter")
  await expect(boldNames).toHaveCount(2)
  await expect(page.locator(".reply-model")).toHaveText([flash.name, pro.name])
  await expect(page.getByText("我的角色叫小夏", { exact: true })).toBeInViewport()
  await page.reload()
  await expect(page.getByRole("button", { name: `选择模型，当前为 ${pro.name}` })).toBeVisible()
  await expect(page.locator(".reply-model")).toHaveText([flash.name, pro.name])
  await page.getByRole("button", { name: "新对话" }).click()
  await expect(page.getByRole("heading", { name: "今天想聊些什么？" })).toBeVisible()
  await input.fill("新的开始")
  await input.press("Enter")
  await expect(boldNames).toHaveCount(1)
  expect(requests).toEqual([
    { message: "我的角色叫小夏", model: flash.id },
    { message: "名字是？", session_id: sessionId, model: pro.id },
    { message: "新的开始", model: pro.id },
  ])
})

test("keeps failed text for retry and preserves the transcript of an expired session", async ({ page }) => {
  const responses = [200, 502, 200, 404]
  await page.route("**/chat", async route => {
    const status = responses.shift()!
    await route.fulfill({ status, json: status === 200 ? { session_id: sessionId, reply: "已收到" } : { detail: "test" } })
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
  await expect(page.getByRole("alert")).toContainText("已过期")
  await page.reload()
  await expect(page.getByRole("alert")).toContainText("已过期")
  await expect(page.locator(".markdown")).toHaveCount(2)
  await page.getByRole("alert").getByRole("button", { name: "新对话" }).click()
  await expect(input).toBeEditable()
  await expect(input).toHaveValue("")
})

test("a new conversation drops a late reply from the previous request", async ({ page }) => {
  let finish!: () => void
  const hold = new Promise<void>(resolve => { finish = resolve })
  await page.route("**/chat", async route => {
    await hold
    await route.fulfill({ json: { session_id: sessionId, reply: "迟到的旧回复" } })
  })
  await page.goto("/")
  const input = page.getByRole("textbox", { name: "消息" })
  await expect(page.getByRole("button", { name: `选择模型，当前为 ${flash.name}` })).toBeVisible()
  await input.fill("慢请求")
  const sent = page.waitForRequest(request => request.url().endsWith("/chat"))
  await input.press("Enter")
  await sent
  await expect(page.getByRole("button", { name: "发送消息" })).toBeDisabled()
  await expect(page.getByRole("button", { name: /^选择模型/ })).toBeDisabled()
  const aborted = page.waitForEvent("requestfailed", request => request.url().endsWith("/chat"))
  await page.getByRole("button", { name: "新对话" }).click()
  finish()
  await aborted
  await input.fill("新草稿")
  await page.reload()
  await expect(input).toHaveValue("新草稿")
  await expect(page.getByText("迟到的旧回复")).toHaveCount(0)
  await expect(page.getByRole("heading", { name: "今天想聊些什么？" })).toBeVisible()
})

test("accepts IME composition and multiline input on a narrow screen", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 700 })
  const requests: string[] = []
  const longCode = "```js\n" + "const longValue = '" + "x".repeat(600) + "'\n```"
  await page.route("**/chat", async route => {
    requests.push(route.request().postDataJSON().message)
    await route.fulfill({ json: { session_id: sessionId, reply: longCode } })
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

test("preserves a withdrawn model's messages and draft until the user picks another model", async ({ page }) => {
  let available = [flash, pro]
  const requests: unknown[] = []
  await page.route("**/models", route => route.fulfill({ json: { default_model: flash.id, models: available } }))
  await page.route("**/chat", route => {
    const body = route.request().postDataJSON()
    requests.push(body)
    if (body.model === pro.id && body.message === "叫什么") {
      available = [flash]
      return route.fulfill({ status: 422, json: { detail: { code: "model_unavailable" } } })
    }
    return route.fulfill({ json: { session_id: sessionId, reply: "小夏" } })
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
  expect(requests.at(-1)).toEqual({ message: "叫什么", session_id: sessionId, model: flash.id })
})

test("opens a saved tab from before model selection without relabelling older replies", async ({ page }) => {
  await page.addInitScript(id => {
    sessionStorage.setItem("moegal.chat.v1", JSON.stringify({
      sessionId: id, turns: [{ id: "older", user: "你好", assistant: "你好呀" }], draft: "继续", expired: false,
    }))
  }, sessionId)
  await page.goto("/")
  await expect(page.locator(".markdown")).toHaveText("你好呀")
  await expect(page.locator(".reply-model")).toHaveCount(0)
  await expect(page.getByRole("textbox", { name: "消息" })).toHaveValue("继续")
  await expect(page.getByRole("button", { name: `选择模型，当前为 ${flash.name}` })).toBeVisible()
})
