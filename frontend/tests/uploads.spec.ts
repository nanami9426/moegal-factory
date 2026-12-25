import { open, unlink } from "node:fs/promises"
import { expect } from "@playwright/test"
import { chooseModel, flash, pro, sessionFrom, test, turnRoute } from "./chat-fixture"

for (const localProject of [true, false]) {
  test(`uses the actual upload location for large models (local project: ${localProject})`, async ({ page }, testInfo) => {
    const project = { id: crypto.randomUUID(), name: "场景", execution_environment: localProject ? "windows" : "sandbox" }
    const preferences = { environment: localProject ? "sandbox" : "windows", windows_available: true, sandbox_available: true }
    const size = 32 * 1024 ** 2 + 1
    const path = testInfo.outputPath("scene.glb")
    // 用磁盘文件模拟浏览器选取大模型，避免通过 Playwright 序列化整个文件。
    const file = await open(path, "wx")
    try { await file.truncate(size) } finally { await file.close() }
    const uploaded: string[] = []
    const uploadBase = "/workspaces/" + project.id + "/uploads"
    await page.route("/auth/execution-environment", route => route.fulfill({ json: preferences }))
    await page.route("/workspaces", route => route.fulfill({ json: [project] }))
    let direct = false
    await page.route("**/workspaces/*/files?**", route => {
      if (route.request().method() === "GET") return route.fulfill({ json: [] })
      const params = new URL(route.request().url()).searchParams
      expect(params.get("path")).toBe("scene.glb")
      expect(params.get("size")).toBe(String(size))
      expect(params.get("execution_environment")).toBe("windows")
      direct = true
      return route.fulfill({ status: 201 })
    })
    await page.route(uploadBase, route => route.fulfill({ json: [] }))
    await page.route(/\/(?:uploads\/drafts|workspaces\/[^/]+\/uploads)\?/, route => {
      const { pathname, searchParams } = new URL(route.request().url())
      expect(searchParams.get("size")).toBe(String(size))
      expect(searchParams.get("execution_environment")).toBe("windows")
      if (pathname === "/uploads/drafts") {
        expect(searchParams.get("workspace_id")).toBe(localProject ? project.id : null)
      }
      uploaded.push(pathname)
      return route.fulfill({ status: 201, json: {
        id: crypto.randomUUID(), name: "scene.glb", size, execution_environment: "windows",
      } })
    })
    try {
      await page.goto("/g/" + project.id)
      const composer = page.getByRole("form", { name: "发送聊天消息" })
      await expect(composer.getByRole("button", { name: "上传文件" })).toBeEnabled()
      const limit = "云端单文件上限为 32 MiB。"
      await composer.getByLabel("选择上传文件").setInputFiles(path)
      if (localProject) await expect(composer.getByRole("button", { name: "发送消息" })).toBeEnabled()
      else {
        await expect(composer.getByText(limit, { exact: false })).toBeVisible()
        await composer.getByRole("button", { name: "移除 scene.glb" }).click()
      }
      await page.getByRole("button", { name: "查看项目文件" }).click()
      const panel = page.getByRole("dialog", { name: "项目文件" })
      await panel.getByLabel("选择要添加的文件").setInputFiles(path)
      if (localProject) await expect.poll(() => direct).toBe(true)
      else {
        await expect(panel.getByText(limit, { exact: false })).toBeVisible()
        expect(direct).toBe(false)
        await panel.getByRole("button", { name: "移除 scene.glb" }).click()
      }
      await panel.getByRole("button", { name: "user_upload 上传原件", exact: true }).click()
      await panel.getByLabel("选择上传文件").setInputFiles(path)
      if (localProject) await expect.poll(() => uploaded).toEqual(["/uploads/drafts", uploadBase])
      else await expect(panel.getByText(limit, { exact: false })).toBeVisible()
      await page.getByRole("button", { name: "关闭项目文件" }).click()
      await page.getByRole("button", { name: "新对话", exact: true }).click()
      await expect(composer.getByRole("button", { name: "移除 scene.glb" })).toHaveCount(0)
      await composer.getByLabel("选择上传文件").setInputFiles(path)
      if (localProject) await expect(composer.getByText(limit, { exact: false })).toBeVisible()
      else await expect(composer.getByRole("button", { name: "发送消息" })).toBeEnabled()
      expect(uploaded).toEqual(localProject ? ["/uploads/drafts", uploadBase] : ["/uploads/drafts"])
    } finally {
      await unlink(path)
    }
  })
}

test("uploads a binary draft, restores it on reload and sends it without text", async ({ page, history }) => {
  const ref = { id: crypto.randomUUID(), name: "设定.bin", size: 3 }
  await page.route("**/uploads/drafts?**", async route => {
    const query = new URL(route.request().url()).searchParams
    expect(query.has("workspace_id")).toBe(false)
    expect(query.get("execution_environment")).toBe("sandbox")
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
  await expect(page.locator(".user-bubble")).toHaveCount(0)
  await expect(page.getByRole("button", { name: "复制提问" })).toHaveCount(0)
  await page.route("**/sessions/*/uploads", route => route.fulfill({ json: [ref] }))
  await page.getByRole("button", { name: "查看本对话文件" }).click()
  const panel = page.getByRole("dialog", { name: "本对话文件" })
  await panel.getByRole("button", { name: "user_upload 上传原件", exact: true }).click()
  await expect(panel.getByRole("link", { name: "下载 设定.bin" })).toBeVisible()
})

test("numbers photos in selection order, previews them and blocks text-only models", async ({ page, history }) => {
  // 未提供视觉能力信息的模型默认允许发送图片；明确为 false 的模型仍然禁止。
  await page.route("**/models", route => route.fulfill({ json: {
    default_model: flash.id, models: [{ id: flash.id, name: flash.name }, pro],
  } }))
  const bytes = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aZFcAAAAASUVORK5CYII=", "base64")
  const refs = ["first.png", "second.png"].map(name => ({ id: crypto.randomUUID(), name, size: bytes.length,
    media_type: "image/png", width: 1, height: 1 }))
  let releaseFirst!: () => void
  const delayed = new Promise<void>(resolve => { releaseFirst = resolve })
  await page.route("**/uploads/drafts?**", async route => {
    const name = new URL(route.request().url()).searchParams.get("name")
    if (name === refs[0].name) await delayed
    return route.fulfill({ status: 201, json: refs.find(ref => ref.name === name) })
  })
  await page.route(/\/uploads\/.*\/preview(?:\?.*)?$/, route => route.fulfill({ contentType: "image/png", body: bytes }))
  await page.route(turnRoute, route => {
    const body = route.request().postDataJSON()
    expect(body.attachment_ids).toEqual(refs.map(ref => ref.id))
    expect(body.model).toBe(flash.id)
    const detail = history.save(body.message, "看到了两张图片", flash, sessionFrom(route), new URL(route.request().url()).pathname.split("/").pop()!)
    detail.turns[0].attachments = refs.map((ref, index) => ({ ...ref, image_index: index + 1 }))
    return route.fulfill({ status: 202, json: detail })
  })
  await page.goto("/")
  await page.getByLabel("选择上传文件").setInputFiles(refs.map(ref => ({ name: ref.name, mimeType: ref.media_type, buffer: bytes })))
  await expect(page.getByRole("button", { name: "查看图片 second.png" })).toBeVisible()
  await expect(page.getByRole("button", { name: "发送消息" })).toBeDisabled()
  releaseFirst()
  await expect(page.getByText(/图1：first.png/)).toBeVisible()
  await expect(page.getByText(/图2：second.png/)).toBeVisible()
  await page.getByRole("button", { name: "查看图1 first.png" }).click()
  await expect(page.getByRole("dialog", { name: "图1 first.png" })).toBeVisible()
  await page.keyboard.press("Escape")
  await chooseModel(page, pro.name)
  await expect(page.getByText("当前模型不支持图片输入，请切换到视觉模型。")).toBeVisible()
  await expect(page.getByRole("button", { name: "发送消息" })).toBeDisabled()
  await chooseModel(page, flash.name)
  await page.getByRole("button", { name: "发送消息" }).click()
  await expect(page.getByText("看到了两张图片")).toBeVisible()
  const cards = page.getByRole("list", { name: "本条消息的附件" }).getByRole("listitem")
  await expect(cards.nth(0)).toContainText("图1：first.png")
  await expect(cards.nth(1)).toContainText("图2：second.png")
  await expect(cards.nth(0).getByRole("button", { name: "查看图1 first.png" })).toBeEnabled()
  await expect(cards.nth(1).getByRole("button", { name: "查看图2 second.png" })).toBeEnabled()
  const first = (await cards.nth(0).boundingBox())!
  const second = (await cards.nth(1).boundingBox())!
  expect(first.y).toBeCloseTo(second.y, 0)
  expect(first.x + first.width).toBeLessThan(second.x)
  await page.setViewportSize({ width: 375, height: 800 })
  await expect(cards.nth(1)).toBeVisible()
  const mobile = (await cards.nth(1).boundingBox())!
  expect(mobile.x + mobile.width).toBeLessThanOrEqual(375)
})

for (const draftAvailable of [true, false]) {
  test(`recovers sent image preview after admission (draft available: ${draftAvailable})`, async ({ page, history }) => {
    const bytes = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aZFcAAAAASUVORK5CYII=", "base64")
    const ref = { id: crypto.randomUUID(), name: "reference.png", size: bytes.length, media_type: "image/png", width: 640, height: 420 }
    let sending = false
    let confirmed = false
    let release!: () => void
    const admission = new Promise<void>(resolve => { release = resolve })
    await page.route("**/uploads/drafts?**", route => route.fulfill({ status: 201, json: ref }))
    await page.route(/\/uploads\/drafts\/.*\/preview(?:\?.*)?$/, route => {
      if (confirmed || (sending && !draftAvailable)) return route.fulfill({ status: 404 })
      return route.fulfill({ contentType: "image/png", body: bytes })
    })
    await page.route(/\/sessions\/.*\/uploads\/.*\/preview(?:\?.*)?$/, route => {
      if (!confirmed) return route.fulfill({ status: 404 })
      return route.fulfill({ contentType: "image/png", body: bytes })
    })
    await page.route(turnRoute, async route => {
      await admission
      const detail = history.save("查看图片", "收到图片", flash, sessionFrom(route), new URL(route.request().url()).pathname.split("/").pop()!)
      detail.turns[0].attachments = [{ ...ref, image_index: 1 }]
      confirmed = true
      await route.fulfill({ status: 202, json: detail })
    })
    await page.goto("/")
    await page.getByLabel("选择上传文件").setInputFiles({ name: ref.name, mimeType: ref.media_type, buffer: bytes })
    await expect(page.getByRole("button", { name: "查看图1 reference.png" })).toBeEnabled()
    await page.getByRole("textbox", { name: "消息" }).fill("查看图片")
    sending = true
    await page.getByRole("button", { name: "发送消息" }).click()
    const card = page.getByRole("list", { name: "本条消息的附件" })
    if (draftAvailable) {
      await expect(card.getByRole("button", { name: "查看图1 reference.png" })).toBeEnabled()
    } else {
      await expect(card.getByRole("button", { name: "重新加载图1 reference.png" })).toBeEnabled()
    }
    release()
    await expect(page.getByText("收到图片")).toBeVisible()
    await expect(card.getByRole("button", { name: "查看图1 reference.png" })).toBeEnabled()
    await expect(card.getByRole("link", { name: "下载 reference.png" })).toBeVisible()
    await card.getByText("图1：reference.png", { exact: true }).click()
    await expect(page.getByRole("dialog", { name: "图1 reference.png" })).toBeVisible()
    await page.keyboard.press("Escape")
    await page.reload()
    await expect(card.getByRole("button", { name: "查看图1 reference.png" })).toBeEnabled()
  })
}

test("pastes an image and keeps its draft after reload", async ({ page }) => {
  const bytes = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aZFcAAAAASUVORK5CYII=", "base64")
  const ref = { id: crypto.randomUUID(), name: "clipboard.png", size: bytes.length, media_type: "image/png", width: 1, height: 1 }
  await page.route("**/uploads/drafts?**", route => route.fulfill({ status: 201, json: ref }))
  await page.route(/\/uploads\/.*\/preview(?:\?.*)?$/, route => route.fulfill({ contentType: "image/png", body: bytes }))
  await page.goto("/")
  const input = page.getByRole("textbox", { name: "消息" })
  const data = await page.evaluateHandle(({ name, bytes }) => {
    const transfer = new DataTransfer()
    transfer.items.add(new File([new Uint8Array(bytes)], name, { type: "image/png" }))
    return transfer
  }, { name: ref.name, bytes: [...bytes] })
  await input.evaluate((element, clipboardData) => {
    element.dispatchEvent(new ClipboardEvent("paste", { clipboardData, bubbles: true, cancelable: true }))
  }, data)
  await expect(page.getByRole("button", { name: "查看图1 clipboard.png" })).toBeEnabled()
  await page.reload()
  await expect(page.getByText(/图1：clipboard.png/)).toBeVisible()
})

for (const width of [1280, 375]) {
  test(`shows ordered attachment cards above the question at ${width}px`, async ({ page, history }) => {
    await page.setViewportSize({ width, height: 800 })
    const session = history.save("你能看到我发你的文章吗？", "看到了。")
    const file = { id: crypto.randomUUID(), name: "GSCFS论文中文译文（修订版附研究方法与实验结果完整对照说明）.docx", size: 4718592 }
    const removed = { id: crypto.randomUUID(), name: "旧版.pdf", size: 1024, deleted: true }
    session.turns[0].attachments = [file, removed]
    const path = "/sessions/" + session.session_id + "/uploads/" + file.id
    await page.route("**" + path, route => route.fulfill({ contentType: "application/octet-stream", body: "download check" }))
    await page.goto("/c/" + session.session_id)
    const cards = page.getByRole("list", { name: "本条消息的附件" })
    const rows = cards.getByRole("listitem")
    await expect(rows).toHaveCount(2)
    await expect(rows.nth(0)).toContainText(file.name)
    await expect(rows.nth(0)).toContainText("DOCX · 4.5 MiB")
    await expect(rows.nth(1)).toContainText(removed.name)
    await expect(rows.nth(1)).toContainText("文件已删除")
    await expect(rows.nth(1).getByRole("link")).toHaveCount(0)
    const first = (await rows.nth(0).boundingBox())!
    const last = (await rows.nth(1).boundingBox())!
    const bubble = (await page.locator(".user-bubble [data-slot=bubble-content]").boundingBox())!
    expect(last.y).toBeGreaterThan(first.y + first.height)
    expect(bubble.y - last.y - last.height).toBeCloseTo(6, 0)
    expect(last.x + last.width).toBeCloseTo(bubble.x + bubble.width, 0)
    expect(first.x).toBeGreaterThanOrEqual(0)
    expect(first.x + first.width).toBeLessThanOrEqual(width)
    const name = rows.first().getByText(file.name, { exact: true })
    expect(await name.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
    const download = page.waitForEvent("download")
    await cards.getByRole("link").click({ position: { x: 5, y: 8 } })
    expect((await download).suggestedFilename()).toBe(file.name)
  })
}

test("retries an attachment in an existing chat using the same draft and turn", async ({ page, history }) => {
  const session = history.save("你好", "你好呀")
  const ref = { id: crypto.randomUUID(), name: "文章.docx", size: 1 }
  let uploads = 0
  const turns: string[] = []
  await page.route("**/uploads/drafts?**", route => {
    uploads++
    return route.fulfill({ status: 201, json: ref })
  })
  await page.route(turnRoute, route => {
    const body = route.request().postDataJSON()
    expect(body.attachment_ids).toEqual([ref.id])
    expect(body.create_session).toBe(false)
    const turnId = new URL(route.request().url()).pathname.split("/").pop()!
    turns.push(turnId)
    if (turns.length === 1) return route.fulfill({ status: 500 })
    const detail = history.save(body.message, "已读到正文", flash, session.session_id, turnId)
    detail.turns.at(-1)!.attachments = [ref]
    return route.fulfill({ status: 202, json: detail })
  })
  await page.goto("/c/" + session.session_id)
  await page.getByLabel("选择上传文件").setInputFiles({ name: ref.name, mimeType: "application/octet-stream", buffer: Buffer.from("x") })
  await page.getByRole("textbox", { name: "消息" }).fill("能看到我发的文章吗？")
  await page.getByRole("button", { name: "发送消息" }).click()
  await page.getByRole("alert").getByRole("button", { name: "重试" }).click()
  await expect(page.getByText("已读到正文")).toBeVisible()
  await expect(page.getByRole("link", { name: ref.name })).toBeVisible()
  expect(uploads).toBe(1)
  expect(turns).toEqual([turns[0], turns[0]])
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
  // 等待账号的上传位置确认后再模拟拖放。
  await expect(form.getByRole("button", { name: "上传文件" })).toBeEnabled()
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
