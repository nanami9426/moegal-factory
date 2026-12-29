import { expect, type Locator, type Page } from "@playwright/test"
import { flash, test, turnRoute } from "./chat-fixture"

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => {
    Object.defineProperty(window, "isTauri", { value: true })
    Object.defineProperty(navigator.clipboard, "writeText", {
      value: async (text: string) => sessionStorage.setItem("test.copied", text),
    })
  })
})

async function downloadFromMenu(page: Page, card: Locator, name: string, path: string): Promise<void> {
  await card.click({ button: "right" })
  const download = page.waitForEvent("download")
  await page.getByRole("menuitem", { name: "下载", exact: true }).click()
  const file = await download
  expect(file.suggestedFilename()).toBe(name)
  expect(new URL(file.url()).pathname).toBe(path)
  await expect(page.getByRole("dialog")).toHaveCount(0)
}

test("desktop attachment menu previews, copies the filename and downloads the original file", async ({ page, history }) => {
  const chat = history.save("查看附件", "已经收到")
  const text = "场景灯光参数"
  const file = { id: crypto.randomUUID(), name: "灯光设定.txt", size: Buffer.byteLength(text) }
  chat.turns[0].attachments = [file]
  const path = "/sessions/" + chat.session_id + "/uploads/" + file.id
  await page.route(path, route => route.fulfill({ contentType: "application/octet-stream", body: text }))
  await page.goto("/c/" + chat.session_id)
  const card = page.getByRole("button", { name: "预览 " + file.name })
  await card.click({ button: "right" })
  await expect(page.getByRole("dialog")).toHaveCount(0)
  await page.getByRole("menuitem", { name: "预览", exact: true }).click()
  const preview = page.getByRole("dialog", { name: file.name })
  await expect(preview.locator("pre")).toHaveText(text)
  // 预览层通过 Portal 挂载，弹层里的右键不能重新打开底下的附件菜单。
  await preview.locator("pre").click({ button: "right" })
  await expect(page.getByRole("menuitem", { name: "下载" })).toHaveCount(0)
  await page.keyboard.press("Escape")
  await expect(preview).toHaveCount(0)

  await card.click({ button: "right" })
  await page.getByRole("menuitem", { name: "复制文件名" }).click()
  await expect.poll(() => page.evaluate(() => sessionStorage.getItem("test.copied"))).toBe(file.name)
  await downloadFromMenu(page, card, file.name, path)
})

test("desktop image menu displays original bytes instead of a resized preview and downloads by attachment ID", async ({ page, history }) => {
  const chat = history.save("预览角色", "收到")
  const bytes = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aZFcAAAAASUVORK5CYII=", "base64")
  const image = { id: crypto.randomUUID(), name: "角色.png", size: bytes.length,
    media_type: "image/png", width: 1, height: 1, image_index: 1 }
  chat.turns[0].attachments = [image]
  const path = "/sessions/" + chat.session_id + "/uploads/" + image.id
  await page.route(path + "/preview", route => route.fulfill({ contentType: "image/png", body: bytes }))
  await page.route(path, route => route.fulfill({ contentType: "application/octet-stream", body: bytes }))
  await page.goto("/c/" + chat.session_id)
  const card = page.getByRole("button", { name: "查看图1 " + image.name })
  await expect(card).toBeEnabled()
  await card.click({ button: "right" })
  const full = page.waitForRequest(path)
  await page.getByRole("menuitem", { name: "查看原图" }).click()
  await full
  const dialog = page.getByRole("dialog", { name: image.name })
  await expect(dialog.getByRole("img")).toHaveJSProperty("naturalWidth", 1)
  await page.keyboard.press("Escape")
  await expect(dialog).toHaveCount(0)
  await downloadFromMenu(page, card, image.name, path)
})

test("deleted desktop attachments have no preview or download action", async ({ page, history }) => {
  const chat = history.save("过期附件", "收到")
  chat.turns[0].attachments = [{ id: crypto.randomUUID(), name: "旧版.pdf", size: 1024, deleted: true }]
  await page.goto("/c/" + chat.session_id)
  await page.getByText("文件已删除", { exact: true }).click({ button: "right" })
  await expect(page.getByRole("menuitem", { name: /下载|预览|查看原图/ })).toHaveCount(0)
})

test("desktop attachment download is only offered after submission has been acknowledged", async ({ page, history }) => {
  const chat = history.save("第一次提问", "收到")
  const file = { id: crypto.randomUUID(), name: "场景.txt", size: 6 }
  let confirm!: () => void
  const receipt = new Promise<void>(resolve => { confirm = resolve })
  await page.route("**/uploads/drafts?**", route => route.fulfill({ status: 201, json: file }))
  await page.route(turnRoute, async route => {
    await receipt
    const turn = new URL(route.request().url()).pathname.split("/").pop()!
    history.save("", "已收到场景", flash, chat.session_id, turn).turns.at(-1)!.attachments = [file]
    await route.fulfill({ status: 202, json: chat })
  })
  await page.goto("/c/" + chat.session_id)
  await page.getByLabel("选择上传文件").setInputFiles({ name: file.name, mimeType: "text/plain", buffer: Buffer.from("黄昏") })
  await page.getByRole("button", { name: "发送消息" }).click()
  const card = page.getByRole("button", { name: "预览 " + file.name })
  try {
    await card.click({ button: "right" })
    await expect(page.getByRole("menuitem", { name: "下载" })).toHaveCount(0)
    await page.keyboard.press("Escape")
  } finally {
    confirm()
  }
  await expect(page.getByText("已收到场景")).toBeVisible()
  await card.click({ button: "right" })
  await expect(page.getByRole("menuitem", { name: "下载", exact: true })).toBeVisible()
})
