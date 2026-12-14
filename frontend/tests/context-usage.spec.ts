import { expect } from "@playwright/test"
import { chooseModel, flash, pro, test, turnRoute } from "./chat-fixture"

const usage = {
  model: { ...flash, name: "Provider · " + flash.name, provider_name: "Provider", provider_id: "provider",
    context_window: 1048576 }, input_tokens: 31454, output_tokens: 515,
  cache_read_tokens: 20736, system_tokens: 1600, tool_tokens: 8200,
}

for (const width of [1280, 320]) {
  test(`hides the ring before sending and keeps upload beside send at ${width}px`, async ({ page, history }) => {
    await page.setViewportSize({ width, height: 720 })
    await page.route(turnRoute, route => history.reply(route, "收到"))
    await page.goto("/")
    const trigger = page.getByRole("button", { name: /^上下文用量/ })
    const upload = page.getByRole("button", { name: "上传文件", exact: true })
    const send = page.getByRole("button", { name: "发送消息" })
    const input = page.getByRole("textbox", { name: "消息" })
    const tools = page.locator(".composer-tools")

    async function expectUploadBesideSend() {
      await expect(upload).toBeVisible()
      await expect(send).toBeVisible()
      const uploadBox = (await upload.boundingBox())!
      const sendBox = (await send.boundingBox())!
      const toolsBox = (await tools.boundingBox())!
      const gap = sendBox.x - uploadBox.x - uploadBox.width
      expect(gap).toBeGreaterThanOrEqual(0)
      expect(gap).toBeLessThanOrEqual(8)
      expect(Math.abs(uploadBox.y + uploadBox.height / 2 - sendBox.y - sendBox.height / 2)).toBeLessThan(1)
      expect(toolsBox.x + toolsBox.width - sendBox.x - sendBox.width).toBeLessThanOrEqual(16)
      expect(sendBox.x + sendBox.width).toBeLessThanOrEqual(width)
    }

    await expect(trigger).toHaveCount(0)
    await input.fill("开始聊天")
    await expect(trigger).toHaveCount(0)
    await expectUploadBesideSend()
    await send.click()
    await expect(page.locator(".markdown").last()).toHaveText("收到")
    await expect(trigger).toBeVisible()
    await expectUploadBesideSend()
    await trigger.click()
    await expect(page.getByRole("dialog", { name: "上下文用量明细" })).toHaveText("暂无用量数据")
    await page.goto("/")
    await expect(trigger).toHaveCount(0)
    await expectUploadBesideSend()
  })
}

test("shows zero cache hits and the full uncached input for a measured miss", async ({ page, history }) => {
  const chat = history.save("你好", "收到")
  Object.assign(chat, { context_usage: { ...usage, cache_read_tokens: 0 } })
  await page.goto("/c/" + chat.session_id)
  await page.getByRole("button", { name: /^上下文用量/ }).click()
  const card = page.getByRole("dialog", { name: "上下文用量明细" })
  await expect(card.locator("dd")).toHaveText(["~1.6K", "~8.2K", "~22.2K", "0%", "31,454 tok", "0 tok", "515 tok"])
})

test("clicking inside the usage card keeps it open", async ({ page, history }) => {
  const chat = history.save("你好", "收到")
  Object.assign(chat, { context_usage: usage })
  await page.goto("/c/" + chat.session_id)
  const trigger = page.getByRole("button", { name: /^上下文用量/ })
  const card = page.getByRole("dialog", { name: "上下文用量明细" })
  await trigger.click()
  await card.getByText("Token 用量").click()
  await expect(card).toBeVisible()
  await card.getByText("31,969 tok").dblclick()
  await expect(card).toBeVisible()
  await page.keyboard.press("Escape")
  await expect(card).toBeHidden()
})

test("shows the measured call and its composition on hover, focus and reload", async ({ page, history }) => {
  const chat = history.save("你好", "收到")
  Object.assign(chat, { context_usage: usage })
  await page.goto("/c/" + chat.session_id)
  const trigger = page.getByRole("button", { name: "上下文用量，已用 3%" })
  const card = page.getByRole("dialog", { name: "上下文用量明细" })
  await trigger.hover()
  await expect(card).toBeVisible()
  await expect(card).toContainText("~32K / 1M")
  await expect(card.locator("dd")).toHaveText(["~1.6K", "~8.2K", "~22.2K", "66%", "10,718 tok", "20,736 tok", "515 tok"])
  await expect(card).toContainText("31,969 tok")
  const usedFraction = await card.locator(".usage-track").evaluate(track =>
    [...track.children].reduce((width, segment) => width + segment.getBoundingClientRect().width, 0)
      / track.getBoundingClientRect().width)
  expect(usedFraction).toBeCloseTo(31969 / 1048576, 3)
  const input = page.getByRole("textbox", { name: "消息" })
  await input.click()
  await expect(card).toBeHidden()
  await input.fill("尚未发送的草稿")
  await chooseModel(page, pro.name)
  await page.keyboard.press("Tab")
  await expect(trigger).toBeFocused()
  await expect(card).toContainText("上次调用 · " + flash.name)
  await page.keyboard.press("Escape")
  await expect(card).toBeHidden()
  await page.keyboard.press("Tab")
  await expect(page.getByRole("button", { name: "上传文件", exact: true })).toBeFocused()
  await page.reload()
  await trigger.hover()
  await expect(card).toContainText("31,969 tok")
  await page.goto("/")
  await expect(page.getByRole("button", { name: /^上下文用量/ })).toHaveCount(0)
})

test.describe("touch", () => {
  test.use({ viewport: { width: 320, height: 568 }, hasTouch: true, isMobile: true })

  test("opens on tap, fits the viewport and shows missing measurements", async ({ page, history }) => {
    const chat = history.save("旧消息", "旧回复")
    Object.assign(chat, { context_usage: { ...usage, model: flash, system_tokens: null, tool_tokens: null, cache_read_tokens: null } })
    await page.goto("/c/" + chat.session_id)
    await page.getByRole("button", { name: "上下文用量", exact: true }).tap()
    const card = page.getByRole("dialog", { name: "上下文用量明细" })
    await expect(card).toBeVisible()
    await card.getByText("Token 用量").tap()
    await expect(card).toBeVisible()
    await expect(card.locator("dd")).toHaveText(["—", "—", "—", "—", "—", "—", "515 tok"])
    const bounds = await card.boundingBox()
    expect(bounds!.x).toBeGreaterThanOrEqual(0)
    expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(320)
    expect(bounds!.y).toBeGreaterThanOrEqual(0)
    await page.getByRole("textbox", { name: "消息" }).tap()
    await expect(card).toBeHidden()
    await page.getByRole("textbox", { name: "消息" }).fill("继续")
    await expect(page.getByRole("button", { name: "发送消息" })).toBeEnabled()
  })
})
