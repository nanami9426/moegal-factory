import { expect } from "@playwright/test"
import { flash, sessionFrom, test, turnRoute } from "./chat-fixture"

test("uploads a binary draft, restores it on reload and sends it without text", async ({ page, history }) => {
  const ref = { id: crypto.randomUUID(), name: "设定.bin", size: 3 }
  await page.route("**/uploads/drafts?**", async route => {
    expect(route.request().postDataBuffer()).toEqual(Buffer.from([0, 42, 255]))
    await route.fulfill({ status: 201, json: ref })
  })
  await page.route(turnRoute, async route => {
    const body = route.request().postDataJSON()
    expect(body.message).toBe("")
    expect(body.attachment_ids).toEqual([ref.id])
    const tid = new URL(route.request().url()).pathname.split("/").pop()!
    const detail = history.save("", "已收到资料", flash, sessionFrom(route), tid)
    detail.turns[0].attachments = [ref]
    await route.fulfill({ status: 202, json: detail })
  })
  await page.goto("/")
  await page.getByLabel("选择上传文件").setInputFiles({ name: ref.name, mimeType: "application/octet-stream", buffer: Buffer.from([0, 42, 255]) })
  await expect(page.getByRole("button", { name: "移除 设定.bin" })).toBeVisible()
  await page.reload()
  await page.getByRole("button", { name: "发送消息" }).click()
  await expect(page.getByText("已收到资料")).toBeVisible()
  await expect(page.getByRole("link", { name: ref.name })).toHaveAttribute("download", ref.name)
  await page.route("**/sessions/*/uploads", route => route.fulfill({ json: [ref] }))
  await page.getByRole("button", { name: "查看本对话文件" }).click()
  await expect(page.getByRole("link", { name: "下载 设定.bin" })).toBeVisible()
})

test("drops multiple files, retries a failed upload and removes a draft", async ({ page }) => {
  const attempts: string[] = []
  await page.route("**/uploads/drafts?**", async route => {
    const name = new URL(route.request().url()).searchParams.get("name")!
    if (name === "B.txt") {
      attempts.push(route.request().headers()["idempotency-key"])
      if (attempts.length === 1) return route.fulfill({ status: 503, json: { detail: "暂时不可用" } })
    }
    await route.fulfill({ status: 201, json: { id: crypto.randomUUID(), name, size: 1 } })
  })
  await page.route("**/uploads/drafts/*", route => route.fulfill({ status: 204 }))
  await page.goto("/")
  const form = page.getByRole("form", { name: "发送聊天消息" })
  const files = await page.evaluateHandle(() => {
    const transfer = new DataTransfer()
    for (const name of ["A.txt", "B.txt"]) transfer.items.add(new File(["x"], name))
    return transfer
  })
  await form.dispatchEvent("drop", { dataTransfer: files })
  const send = page.getByRole("button", { name: "发送消息" })
  await expect(page.getByText(/暂时不可用/)).toBeVisible()
  await expect(send).toBeDisabled()
  await page.getByTitle("重试上传").click()
  await expect(send).toBeEnabled()
  expect(attempts).toHaveLength(2)
  expect(attempts[0]).toBe(attempts[1])
  await page.getByRole("button", { name: "移除 A.txt" }).click()
  await expect(page.getByRole("button", { name: "移除 A.txt" })).toHaveCount(0)
  await expect(page.getByRole("button", { name: "移除 B.txt" })).toBeVisible()
})
