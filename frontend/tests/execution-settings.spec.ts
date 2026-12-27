import { expect, type BrowserContext, type Page } from "@playwright/test"
import { test } from "./chat-fixture"

const endpoint = "/auth/execution-environment"

async function configure(context: BrowserContext, available = true) {
  const data = { environment: "sandbox", windows_available: available, sandbox_available: available }
  const saved: string[] = []
  await context.route(endpoint, route => {
    const request = route.request()
    expect(request.headers()["x-moegal-user"]).toBe("tester")
    if (request.method() === "PUT") {
      const body = request.postDataJSON()
      expect(Object.keys(body)).toEqual(["environment"])
      data.environment = body.environment
      saved.push(data.environment)
    }
    return route.fulfill({ json: data })
  })
  return { data, saved }
}

async function openSettings(page: Page) {
  const mobile = page.getByRole("button", { name: "打开历史侧栏" })
  if (await mobile.isVisible()) await mobile.click()
  await page.getByRole("button", { name: "账号菜单（Tester）" }).click()
  await page.getByRole("menuitem", { name: "设置" }).click()
  await page.getByRole("link", { name: "执行环境" }).click()
  await expect(page).toHaveURL("/settings/execution")
  await expect(page.getByRole("heading", { name: "执行环境" })).toBeVisible()
}

test("saves the account choice and updates the original draft and another tab", async ({ page, context }) => {
  const { saved } = await configure(context)
  const other = await context.newPage()
  await other.goto("/")
  await expect(other.getByRole("textbox", { name: "消息" })).toBeVisible()
  await page.goto("/")
  const draft = page.getByRole("textbox", { name: "消息" })
  await draft.fill("未发出的提问")
  const notice = page.locator(".masthead .chat-toolbar > .execution-notice:first-child")
  await expect(notice).toHaveText("云端")
  await expect(page.locator(".composer-dock .execution-notice")).toHaveCount(0)
  await openSettings(page)
  const cloud = page.getByRole("radio", { name: "云端沙箱" })
  const local = page.getByRole("radio", { name: "本地" })
  await expect(cloud).toBeChecked()
  await expect(local).toHaveAccessibleDescription(/当前没有沙箱隔离。/)
  await expect(page.getByText("当前没有沙箱隔离。", { exact: true })).toBeVisible()
  await local.click()
  await expect(local).toBeChecked()
  await expect(other.locator(".masthead .execution-notice")).toHaveText("本地")
  await page.reload()
  await expect(local).toBeChecked()
  await page.getByRole("button", { name: "返回聊天" }).click()
  await expect(draft).toHaveValue("未发出的提问")
  await expect(notice).toHaveText("本地")
  await expect(notice).toHaveAttribute("title", /无沙箱隔离/)
  await openSettings(page)
  await cloud.click()
  await expect(cloud).toBeChecked()
  await expect(other.getByRole("button", { name: /本地/ })).toHaveCount(0)
  await expect(other.locator(".masthead .execution-notice")).toHaveText("云端")
  expect(saved).toEqual(["windows", "sandbox"])
})

test("keeps the environment beside the toolbar icons on a narrow screen", async ({ page, context, history }) => {
  const { data } = await configure(context)
  data.environment = "windows"
  const chat = history.save("标题很长的普通聊天，用来检查窄屏下顶栏的布局", "完成")
  await page.setViewportSize({ width: 320, height: 720 })
  await page.goto("/c/" + chat.session_id)
  const header = page.locator(".masthead")
  await expect(header.locator(".execution-notice")).toHaveText("本地")
  await expect(header.getByRole("button", { name: "对话轨迹" })).toBeVisible()
  await expect(header.locator(".task-trigger")).toBeInViewport({ ratio: 1 })
  await expect(header.locator(".thread-title")).toBeVisible()
  expect(await header.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
})

test("waits for the preference to save before sending a draft", async ({ page, context }) => {
  await configure(context)
  let finish!: () => void
  const saving = new Promise<void>(resolve => { finish = resolve })
  await page.route(endpoint, async route => {
    if (route.request().method() === "PUT") await saving
    await route.fallback()
  })
  await page.goto("/")
  await page.getByRole("textbox", { name: "消息" }).fill("查看当前目录")
  await openSettings(page)
  await page.getByRole("radio", { name: "本地" }).click()
  await page.getByRole("button", { name: "返回聊天" }).click()
  const send = page.getByRole("button", { name: "发送消息" })
  try {
    await expect(page.locator(".masthead .execution-notice")).toContainText("正在保存执行环境")
    await expect(send).toBeDisabled()
    await expect(page.getByRole("button", { name: "上传文件" })).toBeDisabled()
  } finally {
    finish()
  }
  await expect(page.locator(".masthead .execution-notice")).toHaveText("本地")
  await expect(send).toBeEnabled()
  await expect(page.getByRole("button", { name: "上传文件" })).toBeEnabled()
})

test("switches the open ordinary chat file panel and its upload destination across tabs", async ({ page, context, history }) => {
  const { data } = await configure(context)
  const chat = history.save("切换文件位置", "完成")
  const other = await context.newPage()
  await other.goto("/settings/execution")
  const session = "/sessions/" + chat.session_id
  const uploads: string[] = []
  await page.route(session + "/files?**", route => {
    const query = new URL(route.request().url()).searchParams
    expect(query.get("execution_environment")).toBe(data.environment)
    expect(query.get("path")).toBe("")
    return route.fulfill({ json: [
      { name: "user_upload", kind: "directory" },
      { name: data.environment + " 结果.md", kind: "file" },
    ] })
  })
  await page.route(session + "/file?**", route => {
    const query = new URL(route.request().url()).searchParams
    expect(query.get("execution_environment")).toBe(data.environment)
    expect(query.get("path")).toBe(data.environment + " 结果.md")
    return route.fulfill({ json: { content: data.environment + " 的正文", version: "v1" } })
  })
  await page.route(session + "/uploads", route => route.fulfill({ json: [
    { id: crypto.randomUUID(), name: data.environment + ".glb", size: 2, execution_environment: data.environment },
  ] }))
  await page.route("**/uploads?**", route => {
    const query = new URL(route.request().url()).searchParams
    uploads.push(String(query.get("execution_environment")))
    return route.fulfill({ status: 201, json: {
      id: crypto.randomUUID(), name: "result.glb", size: 2, execution_environment: data.environment,
    } })
  })
  await page.goto("/c/" + chat.session_id)
  await page.getByRole("button", { name: "查看本对话文件" }).click()
  const panel = page.getByRole("dialog", { name: "本对话文件" })
  const originals = panel.getByRole("button", { name: "user_upload 上传原件", exact: true })
  await originals.click()
  await expect(panel.getByRole("link", { name: "下载 sandbox.glb" })).toBeVisible()
  await panel.getByRole("button", { name: "上一级目录" }).click()
  await panel.getByRole("button", { name: "sandbox 结果.md" }).click()
  await expect(panel.getByLabel("文件正文")).toHaveText("sandbox 的正文")
  await other.getByRole("radio", { name: "本地" }).click()
  await expect(panel.getByRole("button", { name: "windows 结果.md" })).toBeVisible()
  await expect(panel.getByLabel("文件正文")).toHaveCount(0)
  await originals.click()
  await expect(panel.getByRole("link", { name: "下载 windows.glb" })).toBeVisible()
  await expect(panel.getByRole("link", { name: "下载 sandbox.glb" })).toHaveCount(0)
  await panel.getByLabel("选择上传文件").setInputFiles({
    name: "result.glb", mimeType: "application/octet-stream", buffer: Buffer.from([1, 2]),
  })
  await expect.poll(() => uploads).toEqual(["windows"])
  await other.getByRole("radio", { name: "云端沙箱" }).click()
  await expect(panel.getByRole("button", { name: "sandbox 结果.md" })).toBeVisible()
  await expect(panel.getByRole("button", { name: "windows 结果.md" })).toHaveCount(0)
  await originals.click()
  await expect(panel.getByRole("link", { name: "下载 sandbox.glb" })).toBeVisible()
  await expect(panel.getByRole("link", { name: "下载 windows.glb" })).toHaveCount(0)
})

test("allows selecting either unavailable environment and retries an unconfirmed update", async ({ page, context }) => {
  const { saved } = await configure(context, false)
  await page.setViewportSize({ width: 320, height: 720 })
  await page.goto("/settings/execution")
  const cloud = page.getByRole("radio", { name: "云端沙箱" })
  const local = page.getByRole("radio", { name: "本地" })
  await expect(cloud).toBeChecked()
  await expect(local).toBeEnabled()
  for (const choice of [local, cloud]) {
    await expect(choice).toHaveAccessibleDescription(/当前不可用.*不会自动切换/)
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320)
  expect(await page.locator(".settings-main").evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
  await page.route(endpoint, route => route.request().method() === "PUT"
    ? route.fulfill({ status: 503 }) : route.fallback())
  await local.click()
  await expect(page.getByRole("alert")).toContainText("未能确认保存结果")
  await expect(cloud).toBeChecked()
  await page.unroute(endpoint)
  await page.getByRole("button", { name: "重新读取" }).click()
  await expect(page.getByRole("alert")).toHaveCount(0)
  await local.click()
  await expect(local).toBeChecked()
  await page.getByRole("button", { name: "返回聊天" }).click()
  await expect(page.locator(".masthead .execution-notice")).toHaveAttribute("title", /命令不可用/)
  await openSettings(page)
  await cloud.click()
  await expect(cloud).toBeChecked()
  expect(saved).toEqual(["windows", "sandbox"])
})

test("keeps the environment on each command and task, including old sandbox records", async ({ page, history }) => {
  const chat = history.save("检查工作目录", "已完成")
  const turn = chat.turns[0]
  turn.executions = [
    { id: "fg", description: "旧命令", command: "pwd", status: "completed", stdout: "", stderr: "", exit_code: 0, truncated: false },
    { id: "ps", execution_environment: "windows", description: "本机命令", command: "Get-Location",
      status: "completed", stdout: "", stderr: "", exit_code: 0, truncated: false },
  ]
  turn.tasks = [{
    id: crypto.randomUUID(), kind: "windows.shell", execution_environment: "windows", description: "本机后台",
    command: "Get-Date", created: 1, started: 1, admitted: 1, state: "completed", queued: false, cancel_requested: false,
    result: { exit_code: 0, stdout: "本机输出" },
  }]
  await page.route("**/tasks/*/logs?*", route => route.fulfill({ json: { entries: [], truncated: false } }))
  await page.goto("/c/" + chat.session_id)
  for (const [name, environment] of [["旧命令", "云端沙箱"], ["本机命令", "本地"]]) {
    const card = page.locator(".command-activity").filter({ hasText: name })
    await card.locator("summary").click()
    await expect(card.getByText("执行环境 · " + environment)).toBeVisible()
  }
  await page.getByRole("button", { name: /本机后台.*已完成/ }).click()
  const detail = page.getByRole("complementary", { name: "任务详情" })
  await expect(detail.getByText("执行环境 · 本地")).toBeVisible()
  await expect(detail.getByRole("heading", { name: "命令" })).toBeVisible()
  await expect(detail.getByText("Get-Date")).toBeVisible()
  await expect(detail.getByText("退出码 0")).toBeVisible()
  await expect(detail.getByLabel("标准输出")).toHaveText("本机输出")
})
