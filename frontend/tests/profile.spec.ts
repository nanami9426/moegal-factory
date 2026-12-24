import { expect, type Page } from "@playwright/test"
import { test, turnRoute, sessionFrom } from "./chat-fixture"

async function openProfile(page: Page, username = "Tester"): Promise<void> {
  await page.getByRole("button", { name: `账号菜单（${username}）` }).click()
  await page.getByRole("menuitem", { name: "设置" }).click()
  await expect(page).toHaveURL("/settings/profile")
}

async function expectProfile(page: Page, username: string): Promise<void> {
  const profile = page.getByRole("main", { name: "基本信息" })
  await expect(profile.getByRole("heading", { name: "基本信息" })).toBeVisible()
  await expect(profile.getByRole("img", { name: "用户头像" })).toHaveAttribute("src", "/avatars/default.svg")
  await expect(profile.getByText("头像", { exact: true })).toBeVisible()
  await expect(profile.getByText("用户名", { exact: true })).toBeVisible()
  await expect(profile.getByText(username, { exact: true })).toBeVisible()
  await expect(page.getByRole("textbox", { name: "消息" })).toHaveCount(0)
  await expect(page.getByRole("button", { name: "查看项目文件" })).toHaveCount(0)
  await expect(page.getByRole("navigation", { name: "聊天导航" })).toHaveCount(0)
  await expect(page.getByRole("button", { name: "打开历史侧栏" })).toHaveCount(0)
  const settings = page.getByRole("navigation", { name: "设置" })
  await expect(settings.getByRole("link")).toHaveText(["个人资料", "模型", "执行环境"])
  await expect(settings.getByRole("link", { name: "个人资料" })).toHaveAttribute("aria-current", "page")
}

async function sampleImage(page: Page, type: "jpeg" | "webp" | "png"): Promise<Buffer> {
  const url = await page.evaluate(format => {
    const canvas = document.createElement("canvas")
    canvas.width = 600
    canvas.height = 200
    const context = canvas.getContext("2d")!
    for (const [index, color] of ["red", "lime", "blue"].entries()) {
      context.fillStyle = color
      context.fillRect(index * 200, 0, 200, 200)
    }
    return canvas.toDataURL("image/" + format)
  }, type)
  return Buffer.from(url.split(",")[1], "base64")
}

test("rejects invalid avatar files locally and lets the user cancel and reselect the same file", async ({ page }) => {
  let writes = 0
  await page.route("**/auth/avatar", route => { writes++; return route.abort() })
  await page.goto("/profile")
  const picker = page.getByLabel("选择头像图片")
  const error = page.getByRole("alert")
  await picker.setInputFiles({ name: "photo.png", mimeType: "image/png", buffer: Buffer.alloc(10 * 1024 * 1024 + 1) })
  await expect(error).toContainText("10 MiB")
  await picker.setInputFiles({ name: "fake.jpg", mimeType: "image/jpeg", buffer: Buffer.from("<svg/>") })
  await expect(error).toContainText("JPG、PNG 或 WebP")
  await picker.setInputFiles({ name: "broken.png", mimeType: "image/png", buffer: Buffer.from("89504e470d0a1a0a", "hex") })
  await expect(error).toContainText("无法读取")
  const file = { name: "photo.webp", mimeType: "image/webp", buffer: await sampleImage(page, "webp") }
  const dialog = page.getByRole("dialog", { name: "裁剪头像" })
  for (let i = 0; i < 2; i++) {
    await picker.setInputFiles(file)
    await expect(dialog).toBeVisible()
    await expect(error).toHaveCount(0)
    await dialog.getByRole("button", { name: "取消" }).click()
    await expect(dialog).toBeHidden()
  }
  await expectProfile(page, "Tester")
  expect(writes).toBe(0)
})

test("pans and zooms a JPEG and retries the exact cropped PNG after a failed save", async ({ page }) => {
  const writes: Buffer[] = []
  await page.route("**/auth/avatar", route => {
    const req = route.request()
    expect(req.method()).toBe("PUT")
    expect(req.headers()["content-type"]).toBe("image/png")
    expect(req.headers()["x-moegal-user"]).toBe("tester")
    writes.push(req.postDataBuffer()!)
    if (writes.length === 1) return route.fulfill({ status: 503 })
    return route.fulfill({ json: { id: "tester", username: "Tester", avatar_version: "changed" } })
  })
  await page.route("**/auth/avatar?v=changed", route => route.fulfill({ contentType: "image/png", body: writes[1] }))
  await page.goto("/profile")
  const chooser = page.waitForEvent("filechooser")
  await page.getByRole("button", { name: "选择新头像" }).click()
  await (await chooser).setFiles({ name: "panorama.jpg", mimeType: "image/jpeg", buffer: await sampleImage(page, "jpeg") })
  const preview = page.getByRole("img", { name: "头像裁剪预览" })
  const color = () => preview.evaluate(el =>
    Array.from((el as HTMLCanvasElement).getContext("2d")!.getImageData(128, 128, 1, 1).data))
  await expect.poll(async () => (await color())[1]).toBeGreaterThan(245)
  const box = (await preview.boundingBox())!
  const y = box.y + box.height / 2
  await page.mouse.move(box.x + box.width / 2, y)
  await page.mouse.down()
  await page.mouse.move(box.x + box.width * 2, y, { steps: 8 })
  await page.mouse.up()
  await expect.poll(async () => (await color())[0]).toBeGreaterThan(245)
  const zoom = page.getByRole("slider", { name: "缩放头像" })
  await zoom.press("End")
  await expect(zoom).toHaveValue("4")
  const save = page.getByRole("button", { name: "保存", exact: true })
  await save.click()
  await expect(page.getByRole("alert")).toContainText("保存失败")
  await expect(zoom).toHaveValue("4")
  await save.click()
  await expect(page.getByRole("dialog")).toHaveCount(0)
  expect(writes).toHaveLength(2)
  expect(writes[1]).toEqual(writes[0])
  expect(writes[1].readUInt32BE(16)).toBe(256)
  expect(writes[1].readUInt32BE(20)).toBe(256)
  const image = page.getByRole("img", { name: "用户头像" })
  await expect(image).toHaveAttribute("src", "/auth/avatar?v=changed")
  const pixel = await image.evaluate(async el => {
    const photo = el as HTMLImageElement
    await photo.decode()
    const context = document.createElement("canvas").getContext("2d")!
    context.drawImage(photo, 0, 0)
    return Array.from(context.getImageData(128, 128, 1, 1).data)
  })
  expect(pixel[0]).toBeGreaterThan(245)
  expect(pixel[1]).toBeLessThan(10)
})

test("ignores an old account response after restoring the default avatar", async ({ page }) => {
  const user = { id: "tester", username: "Tester", avatar_version: "old" }
  await page.route("**/auth/me", route => route.fulfill({ json: user }))
  await page.route("**/auth/avatar?v=old", route => route.fulfill({ path: "public/favicon.png" }))
  await page.route("**/auth/avatar", route => route.fulfill({ json: { ...user, avatar_version: null } }))
  await page.goto("/profile")
  await page.getByRole("button", { name: "恢复默认" }).click()
  const pending = page.waitForRequest("**/auth/me")
  let release!: () => void
  const hold = new Promise<void>(resolve => { release = resolve })
  await page.route("**/auth/me", async route => {
    await hold
    await route.fulfill({ json: user })
  })
  await page.evaluate(() => window.dispatchEvent(new Event("focus")))
  await pending
  const done = page.waitForResponse("**/auth/me")
  try {
    await page.getByRole("dialog").getByRole("button", { name: "恢复默认" }).click()
    await expectProfile(page, "Tester")
  } finally {
    release()
  }
  await (await done).finished()
  await page.getByRole("button", { name: "返回聊天" }).click()
  await expect(page.locator(".account-avatar img")).toHaveAttribute("src", "/avatars/default.svg")
})

test.describe("mobile avatar editor", () => {
  test.use({ viewport: { width: 320, height: 620 }, hasTouch: true, isMobile: true })

  test("drags by touch, updates the drawer and retries a failed reset", async ({ page }) => {
    let avatar: Buffer | null = null
    let failReset = true
    const account = () => ({ id: "tester", username: "Tester", avatar_version: avatar ? "mobile" : null })
    await page.route("**/auth/me", route => route.fulfill({ json: account() }))
    await page.route("**/auth/avatar", route => {
      if (route.request().method() === "DELETE" && failReset) {
        failReset = false
        return route.fulfill({ status: 503 })
      }
      avatar = route.request().postDataBuffer()
      return route.fulfill({ json: account() })
    })
    await page.route("**/auth/avatar?v=mobile", route => route.fulfill({ contentType: "image/png", body: avatar! }))
    await page.goto("/profile")
    await page.getByLabel("选择头像图片").setInputFiles({
      name: "landscape.png", mimeType: "image/png", buffer: await sampleImage(page, "png"),
    })
    const preview = page.getByRole("img", { name: "头像裁剪预览" })
    const box = (await preview.boundingBox())!
    const y = box.y + box.height / 2
    const touch = await page.context().newCDPSession(page)
    await touch.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [{ x: box.x + box.width * .87, y }] })
    await touch.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: [{ x: box.x + box.width * .1, y }] })
    await touch.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] })
    await touch.detach()
    await expect.poll(() => preview.evaluate(el =>
      (el as HTMLCanvasElement).getContext("2d")!.getImageData(128, 128, 1, 1).data[2])).toBe(255)
    await page.getByRole("slider", { name: "缩放头像" }).tap()
    await expect(page.getByRole("slider")).not.toHaveValue("1")
    await page.getByRole("button", { name: "保存", exact: true }).tap()
    await expect(page.getByRole("img", { name: "用户头像" })).toHaveAttribute("src", "/auth/avatar?v=mobile")
    const main = page.locator(".settings-main")
    expect(await main.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
    await page.getByRole("button", { name: "返回聊天" }).tap()
    await page.getByRole("button", { name: "打开历史侧栏" }).tap()
    const drawer = page.getByRole("dialog", { name: "聊天历史" })
    await expect(drawer.locator(".account-avatar img")).toHaveAttribute("src", "/auth/avatar?v=mobile")
    await openProfile(page)
    await page.getByRole("button", { name: "恢复默认" }).tap()
    const confirm = page.getByRole("dialog").getByRole("button", { name: "恢复默认" })
    await confirm.tap()
    await expect(page.getByRole("alert")).toContainText("恢复默认头像失败")
    await confirm.tap()
    await expectProfile(page, "Tester")
  })
})

test("replaces chat navigation and returns to the original project chat with its draft", async ({ page, history }) => {
  const project = { id: crypto.randomUUID(), name: "车站" }
  const session = history.save("旧对话", "已有内容")
  Object.assign(session, { workspace_id: project.id })
  await page.route("**/workspaces", route => route.fulfill({ json: [project] }))
  const chatUrl = `/g/${project.id}/c/${session.session_id}`
  await page.setViewportSize({ width: 1200, height: 800 })
  await page.goto(chatUrl)
  const input = page.getByRole("textbox", { name: "消息" })
  await expect(page.locator(".markdown")).toHaveText("已有内容")
  await input.fill("下一条草稿")
  const nav = page.getByRole("navigation", { name: "聊天导航" })
  await expect(nav.getByRole("button", { name: project.name, exact: true })).toHaveAttribute("aria-expanded", "true")
  await page.getByRole("button", { name: "折叠历史侧栏" }).click()
  await openProfile(page)
  await expectProfile(page, "Tester")
  await expect(page.getByRole("button", { name: "展开历史侧栏" })).toHaveCount(0)
  await page.getByRole("link", { name: "模型" }).click()
  await expect(page).toHaveURL("/settings/models")
  await page.getByRole("link", { name: "个人资料" }).click()
  await page.goBack()
  await expect(page).toHaveURL(chatUrl)
  await expect(nav).toBeHidden()
  await page.getByRole("button", { name: "展开历史侧栏" }).click()
  await expect(nav.getByRole("link", { name: session.title })).toHaveAttribute("aria-current", "page")
  await expect(input).toHaveValue("下一条草稿")
  await page.goForward()
  await expectProfile(page, "Tester")
  await page.reload()
  await expectProfile(page, "Tester")
  await page.getByRole("button", { name: "返回聊天" }).click()
  await expect(page).toHaveURL(chatUrl)
  await expect(input).toHaveValue("下一条草稿")
  await expect(page.locator(".markdown")).toHaveText("已有内容")
})

test("opens the profile from the mobile drawer and keeps chat navigation usable", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 700 })
  await page.goto("/")
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("手机上的草稿")
  const drawer = page.getByRole("dialog", { name: "聊天历史" })
  await page.getByRole("button", { name: "打开历史侧栏" }).click()
  await openProfile(page)
  await expect(drawer).toBeHidden()
  await expectProfile(page, "Tester")
  await page.getByRole("button", { name: "返回聊天" }).click()
  await expect(page).toHaveURL("/")
  await expect(input).toHaveValue("手机上的草稿")

  await page.getByRole("button", { name: "打开历史侧栏" }).click()
  await openProfile(page)
  await page.getByRole("link", { name: "模型" }).click()
  await page.getByRole("button", { name: "返回聊天" }).click()
  await page.getByRole("button", { name: "打开历史侧栏" }).click()
  await drawer.getByRole("button", { name: "新对话", exact: true }).click()
  await expect(page).toHaveURL("/")
  await expect(drawer).toBeHidden()
  await expect(input).toHaveValue("")
})

test("requires login on a direct profile link and shows the current account after login", async ({ page }) => {
  const username = "a".repeat(64)
  let signedIn = false
  await page.route("**/auth/me", route => route.fulfill({
    status: signedIn ? 200 : 401,
    json: signedIn ? { id: "another", username } : {},
  }))
  await page.route("**/auth/login", route => {
    signedIn = true
    return route.fulfill({ json: { id: "another", username } })
  })
  await page.route("**/auth/logout", route => {
    signedIn = false
    return route.fulfill({ status: 204 })
  })
  await page.setViewportSize({ width: 320, height: 700 })
  await page.goto("/profile")
  await expect(page.getByRole("heading", { name: "登录", exact: true })).toBeVisible()
  await page.getByLabel("用户名").fill(username)
  await page.getByLabel("密码").fill("test-password")
  await page.getByRole("button", { name: "登录", exact: true }).click()
  await expect(page).toHaveURL("/settings/profile")
  await expectProfile(page, username)
  expect(await page.locator(".settings-main").evaluate(el => el.scrollWidth)).toBeLessThanOrEqual(
    await page.locator(".settings-main").evaluate(el => el.clientWidth),
  )
  await page.getByRole("button", { name: "返回聊天" }).click()
  await expect(page).toHaveURL("/")
  await page.getByRole("button", { name: "打开历史侧栏" }).click()
  await openProfile(page, username)
  await page.getByRole("button", { name: "返回聊天" }).click()
  await page.getByRole("button", { name: "打开历史侧栏" }).click()
  await page.getByRole("button", { name: `账号菜单（${username}）` }).click()
  await page.getByRole("menuitem", { name: "退出登录" }).click()
  await expect(page.getByRole("heading", { name: "登录", exact: true })).toBeVisible()
  await expect(page.getByRole("main", { name: "基本信息" })).toHaveCount(0)
})

test("does not interrupt a submission when navigating to the profile", async ({ page, history }) => {
  let release!: () => void
  const held = new Promise<void>(resolve => { release = resolve })
  const accepted = page.waitForResponse(turnRoute)
  let sessionId = ""
  let submissions = 0
  await page.route(turnRoute, async route => {
    submissions++
    sessionId = sessionFrom(route)
    await held
    await history.reply(route, "已经完成")
  })
  await page.goto("/")
  try {
    await page.getByRole("textbox", { name: "消息" }).fill("提交中的消息")
    await page.getByRole("button", { name: "发送消息" }).click()
    await expect.poll(() => sessionId).not.toBe("")
    await expect(page).toHaveURL("/c/" + sessionId)
    await openProfile(page)
    await expectProfile(page, "Tester")
    await page.getByRole("link", { name: "模型" }).click()
  } finally {
    release()
  }
  await (await accepted).finished()
  await page.getByRole("button", { name: "返回聊天" }).click()
  await expect(page.getByRole("link", { name: "提交中的消息" })).toBeVisible()
  await expect(page).toHaveURL("/c/" + sessionId)
  await expect(page.locator(".markdown")).toHaveText("已经完成")
  expect(submissions).toBe(1)
})
