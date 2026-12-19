import { expect, type Page } from "@playwright/test"
import { test, turnRoute, sessionFrom, chooseModel, openPickerSection } from "./chat-fixture"
import type { ModelOption } from "../src/models/use-model-catalog"

const flash: ModelOption = {
  id: "deepseek::deepseek-flash", name: "DeepSeek · Flash", provider_id: "deepseek", provider_name: "DeepSeek",
  effort: { supported_levels: ["low", "high", "max"], can_disable: true, default_level: "high" },
}
const astra: ModelOption = {
  id: "openai::gpt-6.3-astra", name: "OpenAI · Astra", provider_id: "openai", provider_name: "OpenAI",
  effort: { supported_levels: ["low", "medium", "high", "xhigh", "max"], can_disable: false },
}

async function setup(page: Page, preferences: Record<string, string> = {}) {
  const models = [flash, astra, { id: "other", name: "Other" }]
  await page.route("/models", route => route.fulfill({ json: { default_model: flash.id, models } }))
  await page.route("/auth/me", route => route.fulfill({ json: {
    id: "tester", username: "Tester", model_efforts: preferences,
  } }))
  await page.route("/auth/model-effort", route => {
    expect(route.request().method()).toBe("PUT")
    expect(route.request().headers()["x-moegal-user"]).toBe("tester")
    const data = route.request().postDataJSON()
    if (data.reasoning_effort === null) delete preferences[data.model]
    else preferences[data.model] = data.reasoning_effort
    return route.fulfill({ json: data })
  })
  return page.getByRole("button", { name: /^选择模型/ })
}

test("offers only supported levels, remembers each model and omits default from the wire", async ({ page, history }) => {
  const picker = await setup(page)
  const sent: Record<string, unknown>[] = []
  await page.route(turnRoute, route => {
    const body = route.request().postDataJSON()
    sent.push(body)
    const id = new URL(route.request().url()).pathname.split("/").at(-1)!
    const detail = history.save(body.message, "答复", { ...flash, reasoning_effort: body.reasoning_effort }, sessionFrom(route), id)
    return route.fulfill({ status: 202, json: detail })
  })
  await page.goto("/")
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("第一条")
  await expect(picker).toHaveText("Flash")
  await expect(picker).toHaveAccessibleName("选择模型，当前为 Flash，推理等级 默认（High）")
  await expect(page.getByRole("button", { name: /^思考强度/ })).toHaveCount(0)
  await picker.focus()
  await picker.press("Enter")
  const rows = page.getByRole("menuitem")
  await expect(rows).toHaveCount(2)
  await expect(rows.nth(0)).toHaveAccessibleName("模型 Flash")
  await expect(rows.nth(1)).toHaveAccessibleName("推理等级 默认（High）")
  await page.keyboard.press("ArrowDown")
  await page.keyboard.press("ArrowRight")
  await expect(page.getByRole("menuitemradio")).toHaveText(["默认（High）", "关闭", "Low", "High", "Max"])
  await page.getByRole("menuitemradio", { name: "Max" }).click()
  await expect(picker).toHaveText("Flash")
  await expect(picker).toHaveAccessibleName("选择模型，当前为 Flash，推理等级 Max")
  await chooseModel(page, "Astra")
  await openPickerSection(page, "推理等级")
  await expect(page.getByRole("menuitemradio")).toHaveText(["默认", "Low", "Medium", "High", "XHigh", "Max"])
  await page.getByRole("menuitemradio", { name: "XHigh" }).click()
  await expect(picker).toHaveText("Astra")
  await expect(picker).toHaveAccessibleName("选择模型，当前为 Astra，推理等级 XHigh")
  await chooseModel(page, "Other")
  await expect(picker).toHaveText("Other")
  await picker.click()
  await expect(rows).toHaveCount(1)
  await expect(rows).toHaveAccessibleName("模型 Other")
  await page.keyboard.press("Escape")
  await chooseModel(page, "Flash")
  await expect(picker).toHaveText("Flash")
  await expect(picker).toHaveAccessibleName("选择模型，当前为 Flash，推理等级 Max")
  await page.reload()
  await expect(picker).toHaveText("Flash")
  await expect(picker).toHaveAccessibleName("选择模型，当前为 Flash，推理等级 Max")
  await input.press("Enter")
  await expect(page.locator(".markdown")).toHaveText("答复")
  expect(sent[0].reasoning_effort).toBe("max")
  await openPickerSection(page, "推理等级")
  await page.getByRole("menuitemradio", { name: /默认/ }).click()
  await expect(picker).toHaveText("Flash")
  await expect(picker).toHaveAccessibleName("选择模型，当前为 Flash，推理等级 默认（High）")
  await input.fill("第二条")
  await input.press("Enter")
  await expect(page.locator(".markdown")).toHaveCount(2)
  expect(sent[1]).not.toHaveProperty("reasoning_effort")
  await page.reload()
  await expect(page.locator(".reply-model")).toHaveText(["Flash · 最高", "Flash · 默认（高）"])
  await expect(page.locator(".model-change")).toHaveCount(0)
})

test("keeps queued effort separate from subsequent changes and fits a small screen", async ({ page, history }) => {
  await page.setViewportSize({ width: 320, height: 620 })
  const picker = await setup(page)
  const session = history.save("慢请求", "", { ...flash, reasoning_effort: "low" })
  session.turns[0].status = "streaming"
  await page.route(turnRoute, route => {
    const body = route.request().postDataJSON()
    expect(body.reasoning_effort).toBe("none")
    const id = new URL(route.request().url()).pathname.split("/").at(-1)!
    Object.assign(session, { queued_messages: [{ id, user: body.message, model: { ...flash, reasoning_effort: "none" } }] })
    return route.fulfill({ json: session, status: 202 })
  })
  await page.goto("/c/" + session.session_id)
  await openPickerSection(page, "模型")
  await expect(page.getByRole("menu")).toHaveCount(1)
  await expect(page.getByRole("menuitemradio")).toHaveText(["Astra", "Flash", "Other"])
  await page.getByRole("menuitem", { name: "返回模型选项" }).click()
  await expect(page.getByRole("menuitem")).toHaveCount(2)
  await page.getByRole("menuitem", { name: /^推理等级/ }).click()
  await expect(page.getByRole("menu")).toHaveCount(1)
  await page.getByRole("menuitemradio", { name: "关闭" }).click()
  await expect(picker).toHaveText("Flash")
  await expect(picker).toHaveAccessibleName("选择模型，当前为 Flash，推理等级 关闭")
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("稍后处理")
  await input.press("Enter")
  const queue = page.getByRole("list", { name: "待发送消息" })
  await expect(queue).toContainText("Flash · 关闭")
  await openPickerSection(page, "推理等级")
  await page.getByRole("menuitemradio", { name: "Max" }).click()
  await expect(picker).toHaveText("Flash")
  await expect(picker).toHaveAccessibleName("选择模型，当前为 Flash，推理等级 Max")
  await expect(queue).toContainText("Flash · 关闭")
  await expect(page.locator(".reply-model")).toHaveText("Flash · 低")
  expect(await page.locator(".composer-tools").evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
})

test("falls back for expired preferences and retains the current choice on a failed save", async ({ page }) => {
  const picker = await setup(page, { [flash.id]: "medium" })
  await page.goto("/")
  await expect(page.getByText(/原思考强度已不可用/)).toBeVisible()
  await expect(picker).toHaveText("Flash")
  await expect(picker).toHaveAccessibleName("选择模型，当前为 Flash，推理等级 默认（High）")
  await page.getByRole("button", { name: "清除偏好" }).click()
  await expect(page.getByText(/原思考强度已不可用/)).toHaveCount(0)
  await page.route("/auth/model-effort", route => route.fulfill({ status: 503 }), { times: 1 })
  await openPickerSection(page, "推理等级")
  await page.getByRole("menuitemradio", { name: "Max" }).click()
  await expect(page.getByRole("alert")).toContainText("思考强度保存失败")
  await expect(picker).toHaveText("Flash")
  await expect(picker).toHaveAccessibleName("选择模型，当前为 Flash，推理等级 默认（High）")
  await openPickerSection(page, "推理等级")
  await page.getByRole("menuitemradio", { name: "Max" }).click()
  await expect(picker).toHaveText("Flash")
  await expect(picker).toHaveAccessibleName("选择模型，当前为 Flash，推理等级 Max")
  await expect(page.getByRole("alert")).toHaveCount(0)
})

test.describe("touch model picker", () => {
  test.use({ hasTouch: true, viewport: { width: 390, height: 740 } })

  test("keeps the brand in long names, shows the level only in the menu and reopens on the main menu", async ({ page }) => {
    const picker = await setup(page, { [flash.id]: "high" })
    const name = "DeepSeek V4 Pro " + "Long".repeat(20)
    const model = { ...flash, name: "DeepSeek · " + name }
    await page.route("/models", route => route.fulfill({ json: { default_model: flash.id, models: [model] } }))
    await page.goto("/")
    await expect(picker).toHaveAttribute("title", name)
    await expect(picker).toHaveText(name)
    expect(await page.locator(".composer-tools").evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
    await picker.tap()
    await expect(page.locator(".picker-value")).toHaveText([name, "High"])
    await page.getByRole("menuitem", { name: /^推理等级/ }).tap()
    await expect(page.getByRole("menu")).toHaveCount(1)
    await page.getByRole("menuitemradio", { name: "Low" }).tap()
    await expect(picker).toHaveAttribute("title", name)
    await picker.tap()
    await expect(page.locator(".picker-value")).toHaveText([name, "Low"])
    await page.getByRole("menuitem", { name: /^模型/ }).tap()
    await expect(page.getByRole("menuitemradio")).toHaveText(name)
    await expect(page.getByRole("menu")).toBeInViewport({ ratio: 1 })
  })
})
