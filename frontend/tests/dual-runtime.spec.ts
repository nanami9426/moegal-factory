import { expect, type Page } from "@playwright/test"
import { liveTest } from "./live-fixture"

const test = liveTest("dual_backend")
const credentials = { username: "cloud-owner", password: "test-password" }

async function selectAccountAction(page: Page, name: string): Promise<void> {
  await page.getByRole("button", { name: /^账号菜单/ }).click()
  await page.getByRole("menuitem", { name, exact: true }).click()
}

async function expectSignedOut(page: Page): Promise<void> {
  await page.getByRole("button", { name: "账号菜单（本机用户）" }).click()
  await expect(page.getByRole("menuitem", { name: "登录", exact: true })).toBeVisible()
  await page.keyboard.press("Escape")
}

async function selectChat(page: Page, label: "本地" | "云端沙箱"): Promise<void> {
  await page.getByRole("button", { name: /^选择聊天位置/ }).click()
  await page.getByRole("menuitemradio", { name: label, exact: true }).click()
  await expect(page.locator(".masthead .execution-notice")).toHaveText(label === "本地" ? "本地" : "云端")
}

async function requestCloud(page: Page): Promise<void> {
  await page.getByRole("button", { name: /^选择聊天位置/ }).click()
  await page.getByRole("menuitemradio", { name: "云端沙箱", exact: true }).click()
  await expect(page.getByRole("dialog", { name: "登录云端" })).toContainText("登录后才能使用云端聊天")
}

async function register(page: Page): Promise<void> {
  await expectSignedOut(page)
  await requestCloud(page)
  await page.getByRole("button", { name: "创建账号" }).click()
  await page.getByLabel("用户名").fill(credentials.username)
  await page.getByLabel("密码").fill(credentials.password)
  await page.getByRole("button", { name: "注册并登录" }).click()
  await expect(page.locator(".masthead .execution-notice")).toHaveText("云端")
}

test("isolates drafts before first upload and streams a cloud reply through the gateway", async ({
  page, live: { ui, api }, request,
}) => {
  await page.goto(ui)
  const input = page.getByRole("textbox", { name: "消息" })
  await expect(page).toHaveURL(ui + "/")
  await input.fill("仅本机可见的草稿")
  await page.getByLabel("选择上传文件").setInputFiles({
    name: "本机素材.glb", mimeType: "application/octet-stream", buffer: Buffer.from("local-only"),
  })
  await expect(page.locator(".draft-attachments")).toContainText("本机素材.glb · 10 B")
  await register(page)
  await expect(input).toBeEmpty()
  await expect(page.getByText("本机素材.glb")).toHaveCount(0)
  await input.fill("云端消息")
  const bytes = Buffer.from("cloud-file")
  await page.getByLabel("选择上传文件").setInputFiles({
    name: "云端素材.glb", mimeType: "application/octet-stream", buffer: bytes,
  })
  const stream = page.waitForRequest(req => req.url().includes("/api/cloud/sessions/") && req.url().includes("/events?"))
  await page.getByRole("button", { name: "发送消息", exact: true }).click()
  expect(new URL((await stream).url()).searchParams.get("as_user")).toBeTruthy()
  await expect(page.locator(".markdown")).toContainText("第一段")
  await request.post(api + "/_test/release/last")
  await expect(page.locator(".markdown")).toContainText("第二段")
  const download = page.locator("a[download='云端素材.glb']")
  const href = await download.getAttribute("href")
  expect(href).toContain("/api/cloud/sessions/")
  const loaded = await page.request.get(ui + href, { headers: { Range: "bytes=0-4" } })
  expect(loaded.status()).toBe(206)
  expect(await loaded.text()).toBe("cloud")
  await expect(page.getByRole("button", { name: /^选择聊天位置/ })).toHaveCount(0)
  await page.getByRole("button", { name: "新对话", exact: true }).click()
  await selectChat(page, "本地")
  await expect(input).toHaveValue("仅本机可见的草稿")
  await expect(page.getByRole("button", { name: "移除 本机素材.glb" })).toBeVisible()
  await selectAccountAction(page, "退出登录")
  await expectSignedOut(page)
  await expect(input).toHaveValue("仅本机可见的草稿")
  expect(await page.evaluate(() => Object.keys(sessionStorage).some(k => k.startsWith("moegal.chat.v4.cloud.")))).toBe(false)
  expect((await page.request.get(ui + "/api/cloud/auth/me")).status()).toBe(401)
  expect((await page.request.get(ui + "/api/local/auth/me")).status()).toBe(200)
})

test("keeps equal IDs distinct when navigating, opening files and deleting the inactive chat", async ({
  page, live: { ui },
}) => {
  await page.goto(ui)
  await register(page)
  const id = crypto.randomUUID()
  const turn = crypto.randomUUID()
  for (const [source, name] of [["local", "本机专用"], ["cloud", "云端专用"]]) {
    const path = ui + "/api/" + source + "/sessions/" + id
    expect((await page.request.put(path + "/turns/" + turn, {
      data: { message: "保存角色设定 " + name, create_session: true },
    })).status()).toBe(202)
    await expect.poll(async () => (await (await page.request.get(path)).json()).turns[0].status).toBe("completed")
    expect((await page.request.patch(path, { data: { title: name } })).ok()).toBe(true)
  }
  await page.goto(ui + "/c/" + id)
  await page.getByRole("link", { name: "本地 · 本机专用" }).click()
  await expect(page.getByText("保存角色设定 本机专用")).toBeVisible()
  await page.getByRole("link", { name: "云端专用" }).click()
  await expect(page).toHaveURL(ui + "/c/" + id)
  await expect(page.getByText("保存角色设定 云端专用")).toBeVisible()
  await expect(page.getByText("保存角色设定 本机专用")).toHaveCount(0)
  await page.goBack()
  await expect(page.getByText("保存角色设定 本机专用")).toBeVisible()
  await page.goForward()
  await expect(page.getByText("保存角色设定 云端专用")).toBeVisible()
  await expect(page.getByRole("link", { name: "本机专用" })).not.toHaveAttribute("aria-current", "page")
  await page.getByRole("button", { name: "查看本对话文件" }).click()
  await page.getByRole("button", { name: "角色", exact: true }).click()
  await page.getByRole("button", { name: "主角.md" }).click()
  await expect(page.getByLabel("文件正文")).toHaveText("小夏是一名动画师。")
  await page.keyboard.press("Escape")
  await page.keyboard.press("Escape")
  const group = page.getByRole("group", { name: "本机专用", exact: true })
  await group.hover()
  await group.getByRole("button", { name: "对话选项" }).click()
  await page.getByRole("menuitem", { name: "删除对话" }).click()
  await page.getByRole("button", { name: "删除", exact: true }).click()
  await expect(group).toHaveCount(0)
  await page.reload()
  await expect(page.getByText("保存角色设定 云端专用")).toBeVisible()
  expect((await page.request.get(ui + "/api/local/sessions/" + id)).status()).toBe(404)
})

test("creates projects on either service and only applies the default to new chats", async ({ page, live: { ui } }) => {
  await page.goto(ui)
  await register(page)
  for (const [target, name, source] of [["本地", "本机场景", "local"], ["云端沙箱", "云端场景", "cloud"]]) {
    await page.getByRole("button", { name: "创建项目", exact: true }).click()
    const dialog = page.getByRole("dialog", { name: "创建项目" })
    await dialog.getByLabel("项目名称").fill(name)
    await dialog.getByLabel(target).check()
    await dialog.getByRole("button", { name: "创建", exact: true }).click()
    await expect(page).toHaveURL(new RegExp(ui + "/g/"))
    await expect(page.locator(".execution-notice")).toHaveText(source === "local" ? "本地" : "云端")
    await expect(page.locator(".masthead .thread-title")).toHaveText(name)
    await expect(page.getByRole("button", { name: /^选择聊天位置/ })).toHaveCount(0)
  }
  await expect(page.getByRole("button", { name: "本机场景", exact: true })).toBeVisible()
  await expect(page.getByRole("button", { name: "云端场景", exact: true })).toBeVisible()
  await page.getByRole("button", { name: "账号菜单（cloud-owner）" }).click()
  await page.getByRole("menuitem", { name: "设置" }).click()
  await page.getByRole("link", { name: "执行环境" }).click()
  await expect(page.getByRole("radio", { name: "云端沙箱" })).toBeChecked()
  await page.getByRole("radio", { name: "本地" }).check()
  await page.getByRole("button", { name: "返回聊天" }).click()
  await expect(page).toHaveURL(/\/g\//)
  await expect(page.locator(".masthead .execution-notice")).toHaveText("云端")
  await page.getByRole("button", { name: "新对话", exact: true }).click()
  await expect(page).toHaveURL(ui + "/")
  await expect(page.getByRole("button", { name: /选择聊天位置/ })).toHaveText("本地")
})

test("does not block local work when cloud auth stalls and never retries a cloud submission locally", async ({
  page, live: { ui },
}) => {
  await page.goto(ui)
  await register(page)
  const input = page.getByRole("textbox", { name: "消息" })
  const sends: string[] = []
  await page.route("**/sessions/*/turns/*", async route => {
    sends.push(route.request().url())
    await route.abort()
  })
  await input.fill("云端待发")
  await page.getByRole("button", { name: "发送消息", exact: true }).click()
  await expect.poll(() => sends.length).toBeGreaterThan(0)
  await page.getByRole("button", { name: "新对话", exact: true }).click()
  await selectChat(page, "本地")
  await input.fill("本机的草稿")
  await page.route("**/api/cloud/auth/me", route => route.abort())
  await page.reload()
  await expect(input).toHaveValue("本机的草稿")
  await page.getByRole("button", { name: "账号菜单（本机用户）" }).click()
  const retry = page.getByRole("menuitem", { name: "重新连接云端" })
  await expect(retry).toBeVisible()
  const before = sends.length
  await page.unroute("**/api/cloud/auth/me")
  await retry.click()
  await expect.poll(() => sends.length).toBeGreaterThan(before)
  expect(new Set(sends).size).toBe(1)
  expect(sends[0]).toContain("/api/cloud/sessions/")
  await expect(input).toHaveValue("本机的草稿")
})

test("keeps the local composer and in-flight upload mounted during cloud sign-out in another tab", async ({
  page, live: { ui }, context,
}) => {
  await page.goto(ui)
  await register(page)
  await selectChat(page, "本地")
  const other = await context.newPage()
  await other.goto(ui + "/")
  await expect(other.getByRole("button", { name: /选择聊天位置/ })).toHaveText("本地")
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("本机输入中")
  const original = await input.elementHandle()
  let release!: () => void
  const hold = new Promise<void>(resolve => { release = resolve })
  await page.route("**/api/local/uploads/drafts?**", async route => {
    await hold
    await route.continue()
  })
  try {
    await page.getByLabel("选择上传文件").setInputFiles({
      name: "本机上传.txt", mimeType: "text/plain", buffer: Buffer.from("hello"),
    })
    await expect(page.locator(".upload-chips")).toContainText("本机上传.txt")
    await other.getByRole("button", { name: "账号菜单（本机用户）" }).click()
    await other.getByRole("menuitem", { name: "退出登录" }).click()
    await expectSignedOut(page)
    expect(await original!.evaluate(element => element.isConnected)).toBe(true)
  } finally {
    release()
    await other.close()
  }
  await expect(page.locator(".draft-attachments")).toContainText("本机上传.txt · 5 B")
  await expect(input).toHaveValue("本机输入中")
})

test("routes a task from the shared list to its owning chat even with identical IDs", async ({ page, live: { ui } }) => {
  await page.goto(ui)
  await register(page)
  const session = crypto.randomUUID()
  const id = crypto.randomUUID()
  const now = new Date().toISOString()
  for (const [source, description] of [["local", "检查素材"], ["cloud", "渲染场景"]]) {
    const summary = { id, session_id: session, workspace_id: null, description, created: now,
      state: "completed", progress: null, cancel_requested: false }
    await page.route("**/api/" + source + "/tasks", route => route.fulfill({ json: [summary] }))
    await page.route("**/api/" + source + "/sessions/" + session, route => route.fulfill({ json: {
      session_id: session, title: description, title_pending: false, updated_at: now,
      turns: [{ id: crypto.randomUUID(), model: { id: "test", name: "Test" }, user: "开始", assistant: "完成",
        tasks: [{ ...summary, created: 1, queued: false, admitted: 2, started: 3, result: null, command: "render" }] }],
    } }))
  }
  await page.route("**/api/cloud/sessions/*/tasks/*/logs?*", route => route.fulfill({ json: {
    truncated: false, entries: [{ seq: 1, stream: "stdout", content: "云端渲染完成" }],
  } }))
  await selectChat(page, "本地")
  await page.getByRole("button", { name: "全部聊天任务" }).click()
  await expect(page.getByRole("button", { name: /检查素材.*本地/ })).toBeVisible()
  await page.getByRole("button", { name: /渲染场景.*云端/ }).click()
  await expect(page).toHaveURL(ui + "/c/" + session)
  await expect(page.getByRole("complementary", { name: "任务详情" }).getByLabel("任务日志")).toHaveText("云端渲染完成")
})

test("keeps a previous cloud account's drafts and pending messages out of a new login", async ({ page, live: { ui } }) => {
  await page.goto(ui)
  await register(page)
  const input = page.getByRole("textbox", { name: "消息" })
  const old = await (await page.request.get(ui + "/api/cloud/auth/me")).json()
  const sends: string[] = []
  await page.route("**/sessions/*/turns/*", async route => {
    sends.push(route.request().headers()["x-moegal-user"])
    await route.abort()
  })
  await input.fill("旧云端账号的消息")
  await page.getByRole("button", { name: "发送消息", exact: true }).click()
  await expect.poll(() => sends.length).toBeGreaterThan(0)
  const previous = sends.length
  const next = await page.request.post(ui + "/api/cloud/auth/register", {
    data: { ...credentials, username: "next-owner" },
  })
  expect(next.status()).toBe(201)
  await page.goto(ui + "/")
  await expect(page.getByRole("button", { name: "账号菜单（next-owner）" })).toBeVisible()
  await expect(input).toBeEmpty()
  expect(await page.evaluate(id => sessionStorage.getItem("moegal.chat.v4.cloud." + id), old.id)).toBeNull()
  expect(sends).toHaveLength(previous)
  expect(new Set(sends)).toEqual(new Set([old.id]))
})

test("opens the standalone cloud UI without requesting a local session", async ({ page, live: { ui } }) => {
  const started: string[] = []
  page.on("request", req => { if (req.url().includes("/api/local/")) started.push(req.url()) })
  // 直接提供云端网页时只装配云端客户端，在这里用两个来源的响应确认启动选择。
  await page.route("**/auth/runtime", route => route.fulfill({ json: { mode: "cloud", cloud_configured: false } }))
  await page.route("**/api/cloud/auth/me", route => route.fulfill({ json: { id: "cloud-user", username: "云端账号" } }))
  await page.route("**/api/cloud/auth/execution-environment", route => route.fulfill({ json: {
    environment: "sandbox", windows_available: false, sandbox_available: true,
  } }))
  await page.route("**/api/cloud/models", route => route.fulfill({ json: { models: [], default_model: null } }))
  await page.route("**/api/cloud/sessions", route => route.fulfill({ json: { sessions: [] } }))
  await page.route("**/api/cloud/workspaces", route => route.fulfill({ json: [] }))
  await page.goto(ui)
  await expect(page).toHaveURL(ui + "/")
  await expect(page.getByRole("textbox", { name: "消息" })).toBeVisible()
  await page.getByRole("button", { name: "账号菜单（云端账号）" }).click()
  await expect(page.getByRole("menuitem", { name: "退出登录" })).toBeVisible()
  await expect(page.getByRole("menuitem", { name: "返回本机" })).toHaveCount(0)
  expect(started).toEqual([])
})

test("requires an explicit local choice when the cloud project filter is selected while signed out", async ({
  page, live: { ui },
}) => {
  await page.goto(ui)
  await expectSignedOut(page)
  await expect(page.getByRole("navigation", { name: "聊天导航" }).getByText("登录云端")).toHaveCount(0)
  await page.getByRole("button", { name: "筛选项目" }).click()
  await page.getByRole("menuitemradio", { name: "云端项目" }).click()
  await page.getByRole("button", { name: "创建项目", exact: true }).click()
  const dialog = page.getByRole("dialog", { name: "创建项目" })
  await dialog.getByLabel("项目名称").fill("试验项目")
  await expect(dialog.getByLabel("云端沙箱")).toBeChecked()
  await expect(dialog.getByRole("button", { name: "创建", exact: true })).toBeDisabled()
  await dialog.getByLabel("本地").check()
  await expect(dialog.getByRole("button", { name: "创建", exact: true })).toBeEnabled()
})

test("changes chat location in the header without navigating and keeps independent drafts", async ({ page, live: { ui } }) => {
  await page.goto(ui + "/")
  await expectSignedOut(page)
  const notice = page.locator(".masthead .execution-notice")
  const input = page.getByRole("textbox", { name: "消息" })
  await expect(notice).toHaveText("本地")
  await expect(page.locator(".composer-dock [aria-label^=选择项目]")).toHaveCount(0)
  await expect(page.getByRole("button", { name: /选择聊天位置/ })).toBeVisible()
  const historyLength = await page.evaluate(() => history.length)
  await input.fill("留在 Windows 的草稿")
  await requestCloud(page)
  const login = page.getByRole("dialog", { name: "登录云端" })
  await expect(login).toContainText("登录后才能使用云端聊天")
  await login.getByRole("button", { name: "取消" }).click()
  await expect(input).toHaveValue("留在 Windows 的草稿")
  await register(page)
  await input.fill("留在云端的草稿")
  await expect(page).toHaveURL(ui + "/")
  for (const target of ["本地", "云端沙箱"] as const) {
    await page.getByRole("button", { name: /^账号菜单/ }).click()
    await expect(page.getByRole("menuitem", { name: "设置", exact: true })).toBeVisible()
    await expect(page.getByRole("menuitem", { name: /返回本机|打开云端/ })).toHaveCount(0)
    await page.keyboard.press("Escape")
    await selectChat(page, target)
    await expect(page).toHaveURL(ui + "/")
    await expect(input).toHaveValue(target === "本地" ? "留在 Windows 的草稿" : "留在云端的草稿")
  }
  expect(await page.evaluate(() => history.length)).toBe(historyLength)
  await page.reload()
  await expect(notice).toHaveText("云端")
  await expect(input).toHaveValue("留在云端的草稿")
  await page.goto(ui + "/local")
  await expect(page).toHaveURL(ui + "/")
  await expect(notice).toHaveText("云端")
  await selectChat(page, "本地")
  await page.goto(ui + "/cloud")
  await expect(page).toHaveURL(ui + "/")
  await expect(notice).toHaveText("本地")
})

test("asks for login before using cloud projects and preserves the project form", async ({ page, live: { ui } }) => {
  await page.goto(ui)
  await expectSignedOut(page)
  const login = page.getByRole("dialog", { name: "登录云端" })
  await page.getByRole("button", { name: "创建项目", exact: true }).click()
  const dialog = page.getByRole("dialog", { name: "创建项目" })
  await dialog.getByLabel("项目名称").fill("云端角色")
  await dialog.getByLabel("云端沙箱").click()
  await expect(login).toContainText("登录后才能使用云端项目")
  await login.getByRole("button", { name: "取消" }).click()
  await expect(dialog.getByLabel("项目名称")).toHaveValue("云端角色")
  await expect(dialog.getByRole("button", { name: "创建", exact: true })).toBeDisabled()
  await dialog.getByRole("button", { name: "登录云端" }).click()
  await login.getByRole("button", { name: "创建账号" }).click()
  await page.getByLabel("用户名").fill(credentials.username)
  await page.getByLabel("密码").fill(credentials.password)
  await page.getByRole("button", { name: "注册并登录" }).click()
  await expect(dialog.getByLabel("项目名称")).toHaveValue("云端角色")
  await expect(dialog.getByLabel("云端沙箱")).toBeChecked()
  await expect(page).toHaveURL(ui + "/")
  await dialog.getByRole("button", { name: "创建", exact: true }).click()
  await expect(page).toHaveURL(/\/g\/[\da-f-]+$/)
  await expect(page.locator(".masthead .execution-notice")).toHaveText("云端")
  expect(await (await page.request.get(ui + "/api/local/workspaces")).json()).toEqual([])
})

test("the new-chat header and settings share one preference without changing the URL", async ({
  page, context, live: { ui },
}) => {
  await page.goto(ui)
  await register(page)
  const header = page.getByRole("button", { name: /^选择聊天位置/ })
  await selectAccountAction(page, "设置")
  await page.getByRole("link", { name: "执行环境" }).click()
  await expect(page.getByRole("radio", { name: "云端沙箱" })).toBeChecked()
  await page.getByRole("radio", { name: "本地" }).check()
  await page.getByRole("button", { name: "返回聊天" }).click()
  await expect(header).toHaveText("本地")
  const settings = await context.newPage()
  try {
    await settings.goto(ui + "/settings/execution")
    const windows = settings.getByRole("radio", { name: "本地" })
    const cloud = settings.getByRole("radio", { name: "云端沙箱" })
    await expect(windows).toBeChecked()
    await selectChat(page, "云端沙箱")
    await expect(cloud).toBeChecked()
    await expect(page).toHaveURL(ui + "/")
    await windows.check()
    await expect(header).toHaveText("本地")
    await page.reload()
    await expect(header).toHaveText("本地")
    await expect(page).toHaveURL(ui + "/")
  } finally {
    await settings.close()
  }
})
