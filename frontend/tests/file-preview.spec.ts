import { expect } from "@playwright/test"
import { OfficeParser } from "officeparser"
import { flash, test, turnRoute } from "./chat-fixture"

test("opens file contents without downloading and leaves unknown formats on an explicit notice", async ({ page, history }) => {
  const session = history.save("请看附件", "收到")
  const source = "<h1>角色设定</h1>"
  const file = { id: crypto.randomUUID(), name: "设定.HTML", size: Buffer.byteLength(source) }
  const archive = { id: crypto.randomUUID(), name: "素材.zip", size: 1024 }
  session.turns[0].attachments = [file, archive]
  let archiveRequests = 0
  let downloads = 0
  page.on("download", () => downloads++)
  await page.route("**/uploads/" + file.id, route => route.fulfill({
    headers: { "Content-Disposition": "attachment", "Content-Type": "application/octet-stream" }, body: source,
  }))
  await page.route("**/uploads/" + archive.id, route => { archiveRequests++; return route.abort() })
  await page.goto("/c/" + session.session_id)
  const preview = page.getByRole("button", { name: "预览 " + file.name })
  await preview.getByText(file.name).click()
  const dialog = page.getByRole("dialog", { name: file.name })
  await expect(dialog.locator("pre")).toHaveText(source)
  await expect(dialog.locator("h1")).toHaveCount(0)
  await page.keyboard.press("Escape")
  await expect(preview).toBeFocused()
  await page.getByRole("button", { name: "预览 " + archive.name }).press("Enter")
  await expect(page.getByRole("dialog").getByRole("status")).toHaveText("暂不支持此文件格式的预览。")
  await page.getByRole("button", { name: "关闭文件预览" }).click()
  expect(archiveRequests).toBe(0)
  expect(downloads).toBe(0)
  const download = page.waitForEvent("download")
  await page.getByRole("link", { name: "下载 " + file.name }).click()
  expect((await download).suggestedFilename()).toBe(file.name)
  await expect(page.getByRole("dialog")).toHaveCount(0)
})

for (const extension of ["docx", "xlsx", "pptx"] as const) {
  test("previews a real " + extension + " attachment inside the dialog", async ({ history, page }) => {
    const source = extension === "xlsx" ? "部件,材质\n披风,丝绸" : "# 角色设定\n\n披风的材质为丝绸。"
    const ast = await OfficeParser.parseOffice(Buffer.from(source), { fileType: extension === "xlsx" ? "csv" : "md" })
    const bytes = Buffer.from((await ast.to(extension)).value)
    const session = history.save("预览设定", "收到")
    const file = { id: crypto.randomUUID(), name: "设定." + extension, size: bytes.length }
    session.turns[0].attachments = [file]
    await page.route("**/uploads/" + file.id, route => route.fulfill({ contentType: "application/octet-stream", body: bytes }))
    await page.goto("/c/" + session.session_id)
    await page.getByRole("button", { name: "预览 " + file.name }).click()
    const dialog = page.getByRole("dialog", { name: file.name })
    await expect(dialog.frameLocator("iframe").getByText(/丝绸/).first()).toBeVisible()
    await expect(dialog.locator("iframe")).toHaveAttribute("sandbox", "")
  })
}

test("opens a PDF in the native reader or explains the missing browser capability", async ({ page, history }) => {
  await page.setContent("<p>Scene reference</p>")
  const bytes = await page.pdf()
  const session = history.save("查看场景", "收到")
  const file = { id: crypto.randomUUID(), name: "场景.pdf", size: bytes.length }
  session.turns[0].attachments = [file]
  let downloads = 0
  page.on("download", () => downloads++)
  await page.route("**/uploads/" + file.id, route => route.fulfill({ contentType: "application/octet-stream", body: bytes }))
  await page.goto("/c/" + session.session_id)
  await page.getByRole("button", { name: "预览 " + file.name }).click()
  const dialog = page.getByRole("dialog", { name: file.name })
  if (await page.evaluate(() => navigator.pdfViewerEnabled)) {
    await expect(dialog.locator('object[type="application/pdf"]')).toHaveAttribute("data", /^blob:/)
  } else {
    await expect(dialog.getByRole("status")).toHaveText("当前浏览器不支持 PDF 预览。")
  }
  await page.getByRole("button", { name: "关闭文件预览" }).click()
  expect(downloads).toBe(0)
})

test("recovers on reopening after a failed request", async ({ page, history }) => {
  const session = history.save("看一下", "收到")
  const file = { id: crypto.randomUUID(), name: "灯光.txt", size: 6 }
  session.turns[0].attachments = [file]
  let available = false
  await page.route("**/uploads/" + file.id, route => available
    ? route.fulfill({ body: "暖光" }) : route.fulfill({ status: 404 }))
  await page.goto("/c/" + session.session_id)
  const trigger = page.getByRole("button", { name: "预览 " + file.name })
  await trigger.click()
  await expect(page.getByRole("dialog").getByRole("status")).toContainText("无法预览")
  await page.keyboard.press("Escape")
  available = true
  await trigger.click()
  await expect(page.getByRole("dialog").locator("pre")).toHaveText("暖光")
})

test("keeps the file preview open as a sent draft becomes a session attachment", async ({ page, history }) => {
  const session = history.save("你好", "你好")
  const file = { id: crypto.randomUUID(), name: "场景笔记.txt", size: 6 }
  let confirm!: () => void
  const receipt = new Promise<void>(resolve => { confirm = resolve })
  await page.route("**/uploads/drafts?**", route => route.fulfill({ status: 201, json: file }))
  await page.route(turnRoute, async route => {
    await receipt
    const turnId = new URL(route.request().url()).pathname.split("/").pop()!
    history.save("", "收到", flash, session.session_id, turnId).turns.at(-1)!.attachments = [file]
    await route.fulfill({ status: 202, json: session })
  })
  await page.route("**/uploads/" + file.id, route => route.fulfill({ body: "黄昏" }))
  await page.goto("/c/" + session.session_id)
  await page.getByLabel("选择上传文件").setInputFiles({ name: file.name, mimeType: "text/plain", buffer: Buffer.from("黄昏") })
  await page.getByRole("button", { name: "发送消息" }).click()
  const dialog = page.getByRole("dialog", { name: file.name })
  try {
    await page.getByRole("button", { name: "预览 " + file.name }).click()
    await expect(dialog.getByRole("status")).toHaveText("正在发送文件…")
  } finally {
    confirm()
  }
  await expect(dialog.locator("pre")).toHaveText("黄昏")
})
