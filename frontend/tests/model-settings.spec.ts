import { expect, type Page } from "@playwright/test"
import { test, turnRoute } from "./chat-fixture"

function option(provider: string, name: string) {
  const id = provider.toLowerCase()
  return { id: id + "::" + name, name: provider + " · " + name, provider_id: id, provider_name: provider }
}

const deepseek = option("DeepSeek", "Shared")
const openai = option("OpenAI", "Shared")
const other = option("Other", "Model B")

async function mockVisibility(page: Page, hidden: string[] = []) {
  const account = { id: "tester", username: "Tester", hidden_model_ids: hidden }
  const catalog = { default_model: deepseek.id, models: [other, deepseek, openai], unavailable_providers: [] as string[] }
  await page.route("/auth/me", route => route.fulfill({ json: account }))
  await page.route("/models", route => route.fulfill({ json: catalog }))
  await page.route("/auth/model-visibility", route => {
    expect(route.request().method()).toBe("PUT")
    expect(route.request().headers()["x-moegal-user"]).toBe("tester")
    account.hidden_model_ids = route.request().postDataJSON().hidden_model_ids
    return route.fulfill({ json: account })
  })
  return { account, catalog }
}

async function openSettings(page: Page) {
  await page.getByRole("button", { name: "账号菜单（Tester）" }).click()
  await page.getByRole("menuitem", { name: "设置" }).click()
  await page.getByRole("link", { name: "模型" }).click()
  await expect(page).toHaveURL("/settings/models")
  await expect(page.getByRole("button", { name: "刷新模型列表" })).toBeEnabled()
}

test("shows new models and providers by default and hides only the matching full ID", async ({ page }) => {
  const { account, catalog } = await mockVisibility(page)
  await page.goto("/")
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("原始草稿")
  await openSettings(page)
  const all = page.getByRole("checkbox", { name: "全选", exact: true })
  await expect(all).toBeChecked()
  const first = page.getByRole("group", { name: "DeepSeek" }).getByRole("checkbox", { name: "Shared" })
  await first.uncheck()
  await expect(page.getByRole("group", { name: "OpenAI" }).getByRole("checkbox", { name: "Shared" })).toBeChecked()
  await page.getByRole("button", { name: "保存更改" }).click()
  await expect(page.getByText("已保存")).toBeVisible()
  expect(account.hidden_model_ids).toEqual([deepseek.id])
  await page.reload()
  await expect(first).not.toBeChecked()
  await page.getByRole("button", { name: "返回聊天" }).click()
  await expect(input).toHaveValue("原始草稿")
  await expect(page.getByText("原模型已隐藏，已自动切换到 Shared。")).toBeVisible()
  catalog.models.push(option("DeepSeek", "New"), option("Fresh", "New Provider"))
  await page.getByRole("button", { name: "选择模型，当前为 Shared" }).click()
  await page.getByRole("menuitem", { name: /^模型/ }).click()
  await expect(page.getByRole("menuitemradio")).toHaveText(["Shared", "New", "Model B", "New Provider"])
  await page.keyboard.press("Escape")
  await page.keyboard.press("Escape")
  await openSettings(page)
  await expect(page.getByRole("checkbox", { name: "New", exact: true })).toBeChecked()
  await expect(page.getByRole("checkbox", { name: "New Provider" })).toBeChecked()
  await expect(first).not.toBeChecked()
})

test("filters bulk changes, retries failed saves and preserves unavailable providers", async ({ page }) => {
  const { account, catalog } = await mockVisibility(page, ["offline::old"])
  catalog.unavailable_providers = ["Offline"]
  catalog.models.push(option("OpenAI", "Extra"))
  await page.route("/auth/model-visibility", route => route.fulfill({ status: 503 }), { times: 1 })
  await page.goto("/settings/models")
  await expect(page.getByText(/暂时不可用：Offline/)).toBeVisible()
  const save = page.getByRole("button", { name: "保存更改" })
  const search = page.getByRole("searchbox")
  await page.getByRole("checkbox", { name: "全选", exact: true }).uncheck()
  await expect(save).toBeDisabled()
  await expect(page.getByText("请至少勾选一个可用模型。")).toBeVisible()
  await page.getByRole("checkbox", { name: "OpenAI", exact: true }).check()
  await search.fill("shared")
  await page.getByRole("checkbox", { name: "全选搜索结果" }).check()
  await search.fill("")
  await expect(page.getByRole("checkbox", { name: "Extra" })).toBeChecked()
  await save.click()
  await expect(page.getByText("保存失败，请重试。")).toBeVisible()
  await expect(page.getByRole("checkbox", { name: "Model B" })).not.toBeChecked()
  await save.click()
  await expect(page.getByText("已保存")).toBeVisible()
  expect(account.hidden_model_ids.sort()).toEqual(["offline::old", other.id])
  await page.getByRole("button", { name: "恢复默认" }).click()
  await save.click()
  await expect(page.getByText("已保存")).toBeVisible()
  expect(account.hidden_model_ids).toEqual([])
})

test("switches to the visible default for the next turn without rewriting history", async ({ page, history }) => {
  await mockVisibility(page)
  const session = history.save("之前的提问", "之前的回答", other)
  const path = "/c/" + session.session_id
  await page.goto(path)
  await expect(page.locator(".reply-model")).toHaveText("Model B")
  await openSettings(page)
  await page.getByRole("checkbox", { name: "Model B" }).uncheck()
  await page.getByRole("button", { name: "保存更改" }).click()
  await expect(page.getByText("已保存")).toBeVisible()
  await page.getByRole("button", { name: "返回聊天" }).click()
  await expect(page).toHaveURL(path)
  await expect(page.locator(".model-change")).toHaveText("模型已从 Model B 切换到 Shared (2)")
  await expect(page.locator(".reply-model")).toHaveText("Model B")
  await page.route(turnRoute, route => {
    const body = route.request().postDataJSON()
    expect(body.model).toBe(deepseek.id)
    const turnId = new URL(route.request().url()).pathname.split("/").at(-1)!
    const detail = history.save(body.message, "新的回答", deepseek, session.session_id, turnId)
    return route.fulfill({ status: 202, json: detail })
  })
  await page.getByRole("textbox", { name: "消息" }).fill("继续")
  await page.getByRole("button", { name: "发送消息" }).click()
  await expect(page.locator(".reply-model")).toHaveText(["Model B", "Shared (2)"])
})

test("offers a way back to model settings on a narrow screen if all visible models go offline", async ({ page }) => {
  const { catalog } = await mockVisibility(page, [deepseek.id])
  catalog.models = [deepseek]
  catalog.unavailable_providers = ["OpenAI", "Other"]
  await page.setViewportSize({ width: 320, height: 640 })
  await page.goto("/")
  await page.getByRole("textbox", { name: "消息" }).fill("未送出")
  await expect(page.getByRole("button", { name: "发送消息" })).toBeDisabled()
  await page.getByRole("button", { name: "模型设置" }).click()
  await expect(page.getByRole("navigation", { name: "设置" })).toBeVisible()
  await expect(page.getByRole("button", { name: "打开历史侧栏" })).toHaveCount(0)
  catalog.models.push(option("New", "x".repeat(140)))
  await page.getByRole("button", { name: "刷新模型列表" }).click()
  await expect(page.getByRole("checkbox", { name: "x".repeat(140) })).toBeChecked()
  const main = page.getByRole("main")
  expect(await main.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true)
  await page.getByRole("checkbox", { name: "Shared" }).check()
  await page.getByRole("button", { name: "保存更改" }).click()
  await expect(page.getByText("已保存")).toBeVisible()
  await page.getByRole("button", { name: "返回聊天" }).click()
  await expect(page.getByRole("button", { name: "发送消息" })).toBeEnabled()
})
