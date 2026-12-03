import { expect } from "@playwright/test"
import { test, chooseModel, flash, pro, turnRoute } from "./chat-fixture"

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
