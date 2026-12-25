import { spawn } from "node:child_process"
import { once } from "node:events"
import { readFile } from "node:fs/promises"
import { createInterface } from "node:readline"
import { fileURLToPath } from "node:url"
import { expect, test as base, type Page } from "@playwright/test"
import { createServer } from "vite"
import { apiProxy } from "../proxy"

async function clipboard(page: Page) {
  return page.evaluate(async () => (await navigator.clipboard.readText()).replace(/\r\n/g, "\n"))
}

async function checkCodeScrolling(page: Page, release: (name: string) => Promise<void>) {
  const blocks = page.locator('[data-streamdown="code-block-body"]')
  const body = blocks.first()
  const offset = () => body.evaluate(el => el.scrollTop)
  const gap = () => body.evaluate(el => el.scrollHeight - el.clientHeight - el.scrollTop)
  await release("code")
  await expect(body).toContainText("line59")
  await expect.poll(offset).toBeGreaterThan(300)
  await expect.poll(gap).toBeLessThan(2)
  const firstEnd = await offset()
  await release("more")
  await expect(body).toContainText("line84")
  await expect.poll(offset).toBeGreaterThan(firstEnd + 200)
  await expect.poll(gap).toBeLessThan(2)

  await body.hover()
  await page.mouse.wheel(0, -300)
  await expect.poll(gap).toBeGreaterThan(250)
  const reading = await offset()
  const codeAtClick = Array.from({ length: 85 }, (_, index) => `const line${index} = ${index};`).join("\n")
  await page.getByRole("button", { name: "复制代码" }).first().click()
  await expect.poll(() => clipboard(page)).toBe(codeAtClick)
  expect(await offset()).toBeCloseTo(reading, 0)
  await release("reading")
  await expect(body).toContainText("line109")
  expect(await offset()).toBeCloseTo(reading, 0)
  expect(await clipboard(page)).toBe(codeAtClick)

  await body.hover()
  await page.mouse.wheel(0, 6000)
  await expect.poll(gap).toBeLessThan(2)
  await release("resume")
  await expect(body).toContainText("line134")
  await expect.poll(gap).toBeLessThan(2)
  await page.mouse.wheel(0, -400)
  await expect.poll(gap).toBeGreaterThan(350)
  const beforeFinish = await offset()
  await release("last")
  await expect(page.locator(".markdown")).toContainText("第二段。")
  await expect(blocks).toHaveCount(2)
  await expect.poll(offset).toBeCloseTo(beforeFinish, 0)
  await expect(blocks.last()).toContainText("line179")
  await expect.poll(() => blocks.last().evaluate(el => el.scrollHeight - el.clientHeight - el.scrollTop)).toBeLessThan(2)
}

const test = base.extend<{ live: { ui: string; api: string } }>({
  live: async ({ page }, use) => {
    const child = spawn("uv", ["run", "--locked", "python", "-u", "-m", "frontend.tests.streaming_backend"], {
      cwd: fileURLToPath(new URL("../../", import.meta.url)), stdio: ["pipe", "pipe", "inherit"],
      env: { ...process.env, PYDANTIC_AI_NO_BANNER: "1" },
    })
    const exited = once(child, "exit")
    const lines = createInterface({ input: child.stdout })
    let uiServer: Awaited<ReturnType<typeof createServer>> | undefined
    try {
      const api = await Promise.race([
        once(lines, "line").then(([line]) => String(line)),
        exited.then(([code]) => { throw new Error("Test API exited during startup: " + code) }),
      ])
      uiServer = await createServer({
        root: fileURLToPath(new URL("../", import.meta.url)), cacheDir: "node_modules/.vite-streaming-test",
        logLevel: "error", server: { port: 0, hmr: false, proxy: apiProxy(api) },
      })
      await uiServer.listen()
      const ui = new URL(uiServer.resolvedUrls!.local[0]).origin
      await use({ ui, api })
    } finally {
      await page.close()
      await uiServer?.close()
      child.stdin.end()
      await exited
      lines.close()
    }
  },
})

test("syncs effort changes across tabs and independent logins while preserving drafts", async ({
  page, browser, live: { ui },
}) => {
  const credentials = { username: "effort-user", password: "test-password" }
  await page.request.post(ui + "/auth/register", { data: credentials })
  await page.goto(ui)
  const draft = page.getByRole("textbox", { name: "消息" })
  await draft.fill("先别发送")
  const tab = await page.context().newPage()
  await tab.goto(ui)
  await tab.getByRole("button", { name: /推理等级 默认/ }).click()
  await tab.getByRole("menuitem", { name: /^推理等级/ }).click()
  await tab.getByRole("menuitemradio", { name: "Max" }).click()
  await expect(page.getByRole("button", { name: /推理等级 Max/ })).toBeVisible()
  await expect(draft).toHaveValue("先别发送")
  await tab.close()
  const device = await browser.newContext()
  try {
    expect((await device.request.post(ui + "/auth/login", { data: credentials })).ok()).toBe(true)
    const other = await device.newPage()
    await other.goto(ui)
    await other.getByRole("button", { name: /推理等级 Max/ }).click()
    await other.getByRole("menuitem", { name: /^推理等级/ }).click()
    await other.getByRole("menuitemradio", { name: "关闭" }).click()
    await expect(other.getByRole("button", { name: /推理等级 关闭/ })).toBeVisible()
  } finally {
    await device.close()
  }
  await page.evaluate(() => window.dispatchEvent(new Event("focus")))
  await expect(page.getByRole("button", { name: /推理等级 关闭/ })).toBeVisible()
  await expect(draft).toHaveValue("先别发送")
})

test("syncs hidden models across tabs and independent logins without losing the draft", async ({
  page, browser, live: { ui },
}) => {
  const credentials = { username: "model-user", password: "test-password" }
  expect((await page.request.post(ui + "/auth/register", { data: credentials })).ok()).toBe(true)
  await page.goto(ui)
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("保留这条草稿")
  const picker = page.getByRole("button", { name: /^选择模型/ })
  await expect(picker).toContainText("deepseek-flash")
  const settings = await page.context().newPage()
  await settings.goto(ui + "/settings/models")
  await settings.getByRole("checkbox", { name: "deepseek-flash" }).uncheck()
  await settings.getByRole("button", { name: "保存更改" }).click()
  await expect(settings.getByText("已保存")).toBeVisible()
  await expect(picker).toContainText("second-model")
  await expect(page.getByText(/已自动切换到/)).toBeVisible()
  await expect(input).toHaveValue("保留这条草稿")
  await settings.close()

  const device = await browser.newContext()
  try {
    expect((await device.request.post(ui + "/auth/login", { data: credentials })).ok()).toBe(true)
    const other = await device.newPage()
    await other.goto(ui + "/settings/models")
    await expect(other.getByRole("checkbox", { name: "deepseek-flash" })).not.toBeChecked()
    await other.getByRole("button", { name: "恢复默认" }).click()
    await other.getByRole("button", { name: "保存更改" }).click()
    await expect(other.getByText("已保存")).toBeVisible()
  } finally {
    await device.close()
  }
  await page.reload()
  await picker.click()
  await page.getByRole("menuitem", { name: /^模型/ }).click()
  await expect(page.getByRole("menuitemradio")).toHaveText(["deepseek-flash", "second-model"])
  await expect(input).toHaveValue("保留这条草稿")
})

test("syncs a cropped avatar across tabs without remounting chat and restores the default", async ({
  page, request, live: { ui, api },
}) => {
  const credentials = { username: "avatar-user", password: "test-password" }
  const registered = await page.request.post(ui + "/auth/register", { data: credentials })
  expect(registered.ok()).toBe(true)
  await page.goto(ui)
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("写一个故事")
  await page.getByRole("button", { name: "发送消息" }).click()
  await expect(page.getByText("正在回复")).toBeVisible()
  await input.fill("留在原来的聊天里")
  const originalInput = await input.elementHandle()
  const profile = await page.context().newPage()
  await profile.goto(ui + "/profile")
  const picture = profile.getByRole("img", { name: "用户头像" })
  const rail = page.locator(".account-avatar img")
  await expect(picture).toHaveAttribute("src", "/avatars/default.svg")
  const file = await readFile(fileURLToPath(new URL("../public/favicon.png", import.meta.url)))
  const chooser = profile.waitForEvent("filechooser")
  await profile.getByRole("button", { name: "更换头像" }).click()
  await (await chooser).setFiles({ name: "头像.png", mimeType: "image/png", buffer: file })
  await profile.getByRole("button", { name: "保存", exact: true }).click()
  await expect(picture).toHaveAttribute("src", /^\/auth\/avatar\?v=.+/)
  const src = (await picture.getAttribute("src"))!
  await expect(rail).toHaveAttribute("src", src)
  await expect(profile.getByRole("navigation", { name: "聊天导航" })).toHaveCount(0)
  await expect.poll(() => rail.evaluate(el => (el as HTMLImageElement).naturalWidth)).toBe(256)
  expect(await originalInput.evaluate(el => el.isConnected)).toBe(true)
  await expect(input).toHaveValue("留在原来的聊天里")
  await profile.reload()
  await expect(picture).toHaveAttribute("src", src)
  await profile.getByRole("button", { name: "恢复默认" }).click()
  const confirmation = profile.getByRole("dialog", { name: "恢复默认头像？" })
  await confirmation.getByRole("button", { name: "取消" }).click()
  await expect(picture).toHaveAttribute("src", src)
  await profile.getByRole("button", { name: "恢复默认" }).click()
  await confirmation.getByRole("button", { name: "恢复默认" }).click()
  await expect(picture).toHaveAttribute("src", "/avatars/default.svg")
  await expect(rail).toHaveAttribute("src", "/avatars/default.svg")
  await expect(profile.getByRole("button", { name: "恢复默认" })).toHaveCount(0)
  expect((await profile.request.get(ui + src)).status()).toBe(404)
  for (const gate of ["thinking", "thinking_more", "first"]) await request.post(api + "/_test/release/" + gate)
  await expect(page.locator(".markdown")).toHaveText("第一段")
  await expect(input).toHaveValue("留在原来的聊天里")
  await profile.close()
})

test("previews a sent attachment after reload and downloads its original bytes only on request", async ({ page, live: { ui } }) => {
  const filename = "场景设定.txt"
  const original = Buffer.from("地点：海边车站\r\n时间：黄昏\r\n")
  await page.request.post(ui + "/auth/register", { data: { username: "preview-user", password: "test-password" } })
  await page.goto(ui)
  await page.getByLabel("选择上传文件").setInputFiles({ name: filename, mimeType: "text/plain", buffer: original })
  await page.getByRole("button", { name: "发送消息" }).click()
  const downloadButton = page.getByRole("link", { name: "下载 " + filename })
  await expect(downloadButton).toBeVisible()
  await page.reload({ waitUntil: "domcontentloaded" })
  let downloads = 0
  page.on("download", () => downloads++)
  await page.getByRole("button", { name: "预览 " + filename }).click()
  await expect(page.getByRole("dialog").locator("pre")).toContainText("地点：海边车站")
  await page.getByRole("button", { name: "关闭文件预览" }).click()
  expect(downloads).toBe(0)
  const downloading = page.waitForEvent("download")
  await downloadButton.click()
  const downloaded = await downloading
  expect(downloaded.suggestedFilename()).toBe(filename)
  expect(await readFile((await downloaded.path())!)).toEqual(original)
})

test("edits and cancels individual queued messages and completes the remaining replies after the page closes", async ({ page, request, live: { ui, api } }) => {
  const account = page.context().request
  await account.post(ui + "/auth/register", { data: { username: "queue-user", password: "test-password" } })
  await page.goto(ui)
  const input = page.getByRole("textbox", { name: "消息" })
  const send = page.getByRole("button", { name: "发送消息" })
  const queue = page.getByRole("list", { name: "待发送消息" })
  const messages = ["第一个问题", "恢复这条\n完整文本", "删除这条", "最后的问题"]
  await input.fill("先开始")
  await send.click()
  await expect(page.getByText("正在回复")).toBeVisible()
  for (const [index, text] of messages.entries()) {
    await input.fill(text)
    await send.click()
    await expect(queue.getByRole("listitem")).toHaveCount(index + 1)
  }
  await page.reload({ waitUntil: "domcontentloaded" })
  await expect(queue.getByRole("listitem")).toHaveCount(4)
  await input.fill("这份草稿应被覆盖")
  await queue.getByRole("listitem").nth(1).getByRole("button", { name: "撤销" }).click()
  await expect(input).toHaveValue(messages[1])
  await expect(input).toBeFocused()
  await queue.getByRole("listitem").filter({ hasText: messages[2] }).getByRole("button", { name: "删除" }).click()
  await expect(queue.locator(".queued-text")).toHaveText([messages[0], messages[3]])
  await expect(queue.locator(".queued-content small")).toHaveText([/默认（高）/, /默认（高）/])
  await expect(input).toHaveValue(messages[1])
  await expect(page.locator(".turn")).toHaveCount(1)
  const { sessions } = await (await account.get(ui + "/sessions")).json()
  await page.close()
  for (const gate of ["thinking", "thinking_more", "first", "code", "more", "reading", "resume", "last", "title"]) {
    await request.post(api + "/_test/release/" + gate)
  }
  await expect.poll(async () => {
    const detail = await (await account.get(ui + "/sessions/" + sessions[0].session_id)).json()
    return detail.turns.filter((turn: { status: string }) => turn.status === "completed").map((turn: { user: string }) => turn.user)
  }, { timeout: 20000 }).toEqual(["先开始", messages[0], messages[3]])
})

test("resumes one streamed reply, reports thinking, and follows code until the reader scrolls away", async ({ page, request, live: { ui, api } }) => {
  const puts: string[] = []
  let accepted = false
  let releaseReceipt!: () => void
  const holdReceipt = new Promise<void>(resolve => { releaseReceipt = resolve })
  try {
    await page.context().grantPermissions(["clipboard-read", "clipboard-write"], { origin: ui })
    const release = async (gate: string) => { await request.post(api + "/_test/release/" + gate) }
    let listReads = 0
    page.on("request", req => { if (new URL(req.url()).pathname === "/sessions") listReads++ })
    await page.route(ui + "/sessions/*/turns/*", async route => {
      puts.push(new URL(route.request().url()).pathname)
      if (puts.length > 1) return route.continue()
      const response = await route.fetch()
      accepted = response.status() === 202
      await holdReceipt
      await route.fulfill({ response })
    })

    await page.goto(ui)
    await page.getByRole("button", { name: "创建账号" }).click()
    await page.getByLabel("用户名").fill("streamer")
    await page.getByLabel("密码").fill("test-password")
    await page.getByRole("button", { name: "注册并登录" }).click()
    const accountMenu = page.getByRole("button", { name: "账号菜单（streamer）" })
    const logout = page.getByRole("menuitem", { name: "退出登录" })
    await expect(accountMenu).toBeVisible()
    const account = await (await page.request.get(ui + "/auth/me")).json()
    const prompt = "帮我写一个发生在海边的夏日故事，开头请描写车站和晚风。"
    const fallback = Array.from(prompt).slice(0, 24).join("") + "…"
    const input = page.getByRole("textbox", { name: "消息" })
    await input.fill(prompt)
    await page.getByRole("button", { name: "发送消息" }).click()
    const row = page.getByRole("link", { name: fallback })
    await expect(row).toHaveAttribute("aria-current", "page")
    await expect.poll(() => accepted).toBe(true)
    await page.reload({ waitUntil: "domcontentloaded" })
    await expect.poll(() => puts.length).toBeGreaterThan(1)
    releaseReceipt()
    await expect(row).toHaveAttribute("aria-current", "page")
    await expect(page.getByText("正在回复")).toBeVisible()
    await expect.poll(() => page.evaluate(id => Object.keys(JSON.parse(sessionStorage.getItem("moegal.chat.v4." + id)!).outbox), account.id)).toEqual([])

    await page.reload({ waitUntil: "domcontentloaded" })
    await expect(page.locator(".turn")).toHaveCount(1)
    await expect(page.getByText("正在回复")).toBeVisible()
    await release("thinking")
    await expect(page.locator(".thinking")).toContainText("正在思考")
    const thought = page.locator(".thinking-text")
    const liveToggle = page.getByRole("button", { name: /正在思考/ })
    const savedToggle = page.getByRole("button", { name: "思考过程" })
    const fullThought = "先确定场景。\n再安排人物出场。"
    await expect(thought).toBeVisible()
    await expect(thought).toHaveText("先确定场景。")
    await expect(page.getByRole("button", { name: "复制回答" })).toHaveCount(0)
    const beforeThinking = listReads
    await expect(page.locator(".thinking")).toContainText(/[2-9] 秒/)
    expect(listReads).toBe(beforeThinking)
    await liveToggle.click()
    await release("thinking_more")
    await expect(liveToggle).toHaveAttribute("aria-expanded", "false")
    await liveToggle.click()
    await expect(thought).toHaveText(fullThought)
    await page.reload({ waitUntil: "domcontentloaded" })
    await expect(page.locator(".thinking")).toContainText("正在思考")
    await expect(thought).toHaveText(fullThought)
    await release("first")
    await expect(page.locator(".markdown")).toHaveText("第一段")
    await page.getByRole("button", { name: "复制回答" }).click()
    await expect.poll(() => clipboard(page)).toBe("**第一段**")
    await expect(savedToggle).toHaveAttribute("aria-expanded", "false")
    await savedToggle.click()
    await expect(thought).toHaveText(fullThought)
    await expect(thought).toBeVisible()
    await page.reload({ waitUntil: "domcontentloaded" })
    await expect(page.locator(".markdown")).toHaveText("第一段")
    await page.getByRole("button", { name: "新对话" }).click()
    await input.fill("另一段对话的草稿")
    await row.click()
    await expect(page.locator(".markdown")).toHaveText("第一段")
    await checkCodeScrolling(page, release)
    await input.fill("继续写下去")
    // Hold history polling to verify that title delivery works through the open event stream.
    await page.route(ui + "/sessions", route => route.fulfill({ status: 503 }))
    const title = await request.post(api + "/_test/release/title")
    expect((await title.json()).calls).toBe(1)
    await expect(page.getByRole("link", { name: "海边的夏天" })).toHaveAttribute("aria-current", "page")
    await expect(page.locator(".thread-title")).toHaveText("海边的夏天")
    await expect(input).toHaveValue("继续写下去")
    await expect(page.locator(".turn")).toHaveCount(1)
    expect(new Set(puts).size).toBe(1)
    await page.getByRole("button", { name: "新对话" }).click()
    await expect(input).toHaveValue("另一段对话的草稿")
    await page.getByRole("link", { name: "海边的夏天" }).click()
    const historyCode = page.locator('[data-streamdown="code-block-body"]').first()
    await expect(historyCode).toContainText("line144")
    expect(await historyCode.evaluate(el => el.scrollTop)).toBe(0)
    await expect(savedToggle).toHaveAttribute("aria-expanded", "false")
    await savedToggle.click()
    await expect(thought).toHaveText(fullThought)
    const entry = page.getByRole("group", { name: "海边的夏天", exact: true })
    await entry.hover()
    await entry.getByRole("button", { name: "对话选项" }).click()
    await page.getByRole("menuitem", { name: "删除对话" }).click()
    await page.getByRole("alertdialog").getByRole("button", { name: "删除", exact: true }).click()
    await expect(page.getByRole("heading", { name: "今天想聊些什么？" })).toBeVisible()
    await expect(input).toHaveValue("另一段对话的草稿")
    expect((await page.request.get(ui + puts[0].split("/turns/")[0])).status()).toBe(404)
    expect((await page.request.put(ui + puts[0], { data: { message: prompt, create_session: true } })).status()).toBe(410)
    const otherTab = await page.context().newPage()
    await otherTab.goto(ui)
    await expect(otherTab.getByRole("button", { name: "账号菜单（streamer）" })).toBeVisible()
    await accountMenu.click()
    await logout.click()
    await expect(page.getByRole("heading", { name: "登录" })).toBeVisible()
    await expect(otherTab.getByRole("heading", { name: "登录" })).toBeVisible()
    await page.getByRole("button", { name: "创建账号" }).click()
    await page.getByLabel("用户名").fill("another-user")
    await page.getByLabel("密码").fill("another-password")
    await page.getByRole("button", { name: "注册并登录" }).click()
    await expect(input).toHaveValue("")
    await expect(otherTab.getByRole("button", { name: "账号菜单（another-user）" })).toBeVisible()
    await page.getByRole("button", { name: "账号菜单（another-user）" }).click()
    await logout.click()
    await page.getByLabel("用户名").fill("streamer")
    await page.getByLabel("密码").fill("test-password")
    await page.getByRole("button", { name: "登录", exact: true }).click()
    await expect(accountMenu).toBeVisible()
    await otherTab.close()
  } finally {
    releaseReceipt()
  }
})

test("persists an ordinary chat file written by the model and previews it after reload", async ({
  page, live: { ui, api }, request,
}) => {
  await request.post(api + "/_test/release/title")
  await page.request.post(ui + "/auth/register", { data: { username: "workspace-user", password: "test-password" } })
  await page.goto(ui)
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("保存角色设定")
  await expect(page.getByRole("button", { name: "查看本对话文件" })).toHaveCount(0)
  // 首次加载时模型目录晚于输入框就绪。等发送按钮可用再提交。
  await page.getByRole("button", { name: "发送消息", exact: true }).click()
  await expect(page.locator(".markdown")).toHaveText("已保存角色设定")
  await page.reload()
  await page.getByRole("button", { name: "查看本对话文件" }).click()
  const panel = page.getByRole("dialog", { name: "本对话文件" })
  await expect(panel.getByText("对话根目录")).toBeVisible()
  await panel.getByRole("button", { name: "角色", exact: true }).click()
  await panel.getByRole("button", { name: "主角.md" }).click()
  await expect(panel.getByLabel("文件正文")).toHaveText("小夏是一名动画师。")
  await expect(panel.getByRole("button", { name: /编辑|删除|保存/ })).toHaveCount(0)
  await panel.getByRole("button", { name: "上一级目录" }).click()
  await expect(panel.getByRole("button", { name: "主角.md" })).toBeVisible()
  await panel.getByRole("button", { name: "上一级目录" }).click()
  const uploads = panel.getByRole("button", { name: "user_upload 上传原件", exact: true })
  await expect(uploads).toBeVisible()
  await expect(panel.getByRole("button", { name: "上一级目录" })).toHaveCount(0)
})

test("manages ordinary workspace files and copies an upload without changing the original", async ({
  page, live: { ui, api }, request,
}) => {
  await request.post(api + "/_test/release/title")
  await page.request.post(ui + "/auth/register", { data: { username: "files-user", password: "test-password" } })
  await page.goto(ui)
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("保存角色设定")
  await page.getByRole("button", { name: "发送消息", exact: true }).click()
  await expect(page.locator(".markdown")).toHaveText("已保存角色设定")
  await page.getByRole("button", { name: "查看本对话文件" }).click()
  const panel = page.getByRole("dialog", { name: "本对话文件" })
  const row = (name: string) => panel.getByRole("listitem").filter({
    has: page.getByRole("button", { name, exact: true }),
  })
  const action = async (name: string, label: string) => {
    await row(name).getByRole("button", { name: "更多操作" }).click()
    await page.getByRole("menuitem", { name: label }).click()
  }
  await panel.getByRole("button", { name: "新建文件夹" }).click()
  await page.getByLabel("文件夹名称").fill("输出")
  await page.getByRole("button", { name: "创建", exact: true }).click()
  await expect(row("输出")).toBeVisible()
  const name = "原始模型.glb"
  const bytes = Buffer.from([0, 1, 2, 255])
  const originals = panel.getByRole("button", { name: "user_upload 上传原件", exact: true })
  await originals.click()
  await panel.getByLabel("选择上传文件").setInputFiles({ name, mimeType: "model/gltf-binary", buffer: bytes })
  await panel.getByRole("button", { name: "复制 " + name }).click()
  await page.getByLabel("目标路径").fill("头模.glb")
  await page.getByRole("button", { name: "确认复制" }).click()
  await expect(page.getByRole("dialog", { name: "复制" })).toHaveCount(0)
  await panel.getByRole("button", { name: "上一级目录" }).click()
  await expect(row("头模.glb")).toContainText("4 B")
  await action("头模.glb", "重命名")
  await page.getByLabel("新名称").fill("角色.glb")
  await page.getByRole("button", { name: "确认重命名" }).click()
  await action("角色.glb", "移动")
  await page.getByRole("button", { name: "选择目录" }).click()
  await page.getByRole("region", { name: "选择目录" }).getByRole("button", { name: "输出" }).click()
  await page.getByRole("button", { name: "选定此目录" }).click()
  await expect(page.getByLabel("目标路径")).toHaveValue("输出/角色.glb")
  await page.getByRole("button", { name: "确认移动" }).click()
  await expect(row("角色.glb")).toHaveCount(0)
  await panel.getByRole("button", { name: "输出", exact: true }).click()
  const downloading = page.waitForEvent("download")
  await panel.getByRole("link", { name: "下载 角色.glb" }).click()
  const saved = await downloading
  expect(saved.suggestedFilename()).toBe("角色.glb")
  expect(await readFile((await saved.path())!)).toEqual(bytes)
  const picture = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aZFcAAAAASUVORK5CYII=", "base64")
  await panel.getByLabel("选择要添加的文件").setInputFiles({ name: "封面.png", mimeType: "image/png", buffer: picture })
  await panel.getByRole("button", { name: "封面.png" }).click()
  await expect(page.getByRole("img", { name: "封面.png" })).toHaveJSProperty("naturalWidth", 1)
  await page.getByRole("button", { name: "关闭文件预览" }).click()
  await panel.getByRole("button", { name: "上一级目录" }).click()
  await action("输出", "删除")
  await expect(page.getByText(/及其所有内容/)).toBeVisible()
  await page.getByRole("button", { name: "取消", exact: true }).click()
  await action("输出", "删除")
  await page.getByRole("button", { name: "确认删除" }).click()
  await expect(row("输出")).toHaveCount(0)
  await expect(row("角色")).toBeVisible()
  await originals.click()
  await expect(panel.getByRole("link", { name: "下载 " + name })).toBeVisible()
})

test("creates a project, saves a file through the model, and reopens a project session", async ({ page, live: { ui, api }, request }) => {
  await request.post(api + "/_test/release/title")
  await page.goto(ui)
  await page.getByRole("button", { name: "创建账号" }).click()
  await page.getByLabel("用户名").fill("artist")
  await page.getByLabel("密码").fill("artist-password")
  await page.getByRole("button", { name: "注册并登录" }).click()
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("保存角色设定")
  await page.getByRole("button", { name: "创建项目" }).click()
  const dialog = page.getByRole("dialog", { name: "创建项目" })
  await dialog.getByLabel("项目名称").fill("夏日车站")
  await dialog.getByRole("button", { name: "创建", exact: true }).click()
  const projectChoice = page.getByRole("button", { name: "选择项目，当前为 夏日车站" })
  await expect(projectChoice).toBeVisible()
  await expect(input).toBeFocused()
  await expect(input).toHaveValue("保存角色设定")
  await input.press("Enter")
  await expect(page.locator(".markdown")).toHaveText("已保存角色设定")
  await page.reload()
  await expect(page.getByRole("button", { name: "夏日车站", exact: true })).toHaveAttribute("aria-expanded", "true")
  await page.getByRole("button", { name: "查看项目文件" }).click()
  const panel = page.getByRole("dialog", { name: "项目文件" })
  await panel.getByRole("button", { name: "角色", exact: true }).click()
  await panel.getByRole("button", { name: "主角.md" }).click()
  await expect(panel.getByLabel("文件正文")).toHaveText("小夏是一名动画师。")
  await panel.getByRole("button", { name: "关闭项目文件" }).click()
  await page.getByRole("button", { name: "新对话", exact: true }).click()
  await expect(page.getByRole("button", { name: "选择项目，当前为 普通聊天" })).toBeVisible()
  await expect(page.getByRole("button", { name: "查看项目文件" })).toHaveCount(0)
  await input.fill("普通聊天的草稿")
  await page.getByRole("link", { name: "海边的夏天" }).click()
  await expect(page.getByRole("button", { name: "查看项目文件" })).toBeVisible()
  await expect(projectChoice).toBeHidden()
  await page.getByRole("link", { name: "Moegal 主页" }).click()
  await expect(input).toHaveValue("普通聊天的草稿")
  await page.getByRole("button", { name: "在「夏日车站」中新建聊天" }).click()
  await expect(projectChoice).toBeVisible()
  await expect(input).toHaveValue("")
  const other = await page.context().newPage()
  await other.goto(ui)
  await other.getByRole("button", { name: "夏日车站", exact: true }).click()
  await other.getByRole("link", { name: "海边的夏天" }).click()
  await expect(other.locator(".markdown")).toHaveText("已保存角色设定")
  await page.getByRole("button", { name: "「夏日车站」的更多选项" }).click()
  await page.getByRole("menuitem", { name: "移除项目" }).click()
  await page.getByRole("alertdialog").getByRole("button", { name: "永久删除" }).click()
  for (const tab of [page, other]) {
    await expect(tab.getByRole("button", { name: "选择项目，当前为 普通聊天" })).toBeVisible()
    await expect(tab.getByRole("button", { name: "夏日车站", exact: true })).toHaveCount(0)
    await expect(tab.getByRole("button", { name: "查看项目文件" })).toHaveCount(0)
  }
  await other.close()
})
