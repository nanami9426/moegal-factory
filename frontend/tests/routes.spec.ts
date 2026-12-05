import { expect } from "@playwright/test"
import { test, turnRoute, sessionFrom } from "./chat-fixture"

test("navigates by URL through both kinds of chat, including back, forward and refresh", async ({ page, history }) => {
  const project = { id: crypto.randomUUID(), name: "车站" }
  await page.route("**/workspaces", route => route.fulfill({ json: [project] }))
  await page.route(turnRoute, route => history.reply(route, "已收到"))
  await page.goto("/")
  const input = page.getByRole("textbox", { name: "消息" })
  const send = page.getByRole("button", { name: "发送消息" })
  await input.fill("普通聊天")
  const first = page.waitForRequest(req => req.method() === "PUT")
  await send.click()
  const ordinary = "/c/" + new URL((await first).url()).pathname.split("/")[2]
  await expect(page).toHaveURL(ordinary)
  await expect(page.locator(".markdown")).toHaveText("已收到")
  const projectHome = "/g/" + project.id
  await page.getByRole("button", { name: "在「车站」中新建聊天" }).click()
  await expect(page).toHaveURL(projectHome)
  await input.fill("项目聊天")
  const second = page.waitForRequest(req => req.method() === "PUT")
  await send.click()
  const projectChat = projectHome + "/c/" + new URL((await second).url()).pathname.split("/")[2]
  await expect(page).toHaveURL(projectChat)
  await expect(page.getByRole("link", { name: "项目聊天" })).toHaveAttribute("href", projectChat)
  await page.goBack()
  await expect(page).toHaveURL(projectHome)
  await expect(page.getByRole("heading", { name: "今天想聊些什么？" })).toBeVisible()
  await page.goBack()
  await expect(page).toHaveURL(ordinary)
  await expect(page.locator(".markdown")).toHaveText("已收到")
  await page.goForward()
  await page.goForward()
  await page.reload()
  await expect(page).toHaveURL(projectChat)
  await expect(page.getByRole("button", { name: "查看项目文件" })).toBeVisible()
})

for (const mistake of ["wrong project", "omitted project", "extra project"]) {
  test("offers a correction for an accessible chat with " + mistake, async ({ page, history }) => {
    const session = history.save("分镜", "车站的第一幕")
    const project = crypto.randomUUID()
    const ordinary = "/c/" + session.session_id
    const inProject = "/g/" + project + "/c/" + session.session_id
    const belongsToProject = mistake !== "extra project"
    if (belongsToProject) Object.assign(session, { workspace_id: project })
    const wrong = mistake === "omitted project" ? ordinary : "/g/" + crypto.randomUUID() + "/c/" + session.session_id
    const correct = belongsToProject ? inProject : ordinary
    await page.goto(wrong)
    await expect(page.getByText("404", { exact: true })).toBeVisible()
    await expect(page).toHaveURL(wrong)
    await expect(page.getByText("车站的第一幕")).toHaveCount(0)
    await expect(page.getByRole("button", { name: "查看项目文件" })).toHaveCount(0)
    const link = page.getByRole("link", { name: correct, exact: true })
    await expect(link).toHaveAttribute("href", correct)
    await link.click()
    await expect(page).toHaveURL(correct)
    await expect(page.locator(".markdown")).toHaveText("车站的第一幕")
  })
}

test("distinguishes missing, deleted, unknown and malformed links", async ({ page }) => {
  const id = crypto.randomUUID()
  const projectHome = "/g/" + crypto.randomUUID()
  const missing = projectHome + "/c/" + id
  await page.goto(missing)
  await expect(page.getByRole("heading", { name: "找不到这段聊天" })).toBeVisible()
  await expect(page.getByRole("link")).toHaveCount(1)
  await expect(page.getByRole("link", { name: "返回首页" })).toHaveAttribute("href", "/")
  await page.route("**/sessions/" + id, route => route.fulfill({ status: 404, json: { detail: { code: "session_deleted" } } }))
  await page.reload()
  await expect(page.getByRole("heading", { name: "这段聊天已删除" })).toBeVisible()
  await expect(page).toHaveURL(missing)
  for (const [path, heading] of [
    ["/g/" + id, "找不到这个项目"], ["/c/invalid", "找不到这段聊天"],
    [projectHome + "/" + id, "找不到这个页面"], ["/unknown", "找不到这个页面"],
  ]) {
    await page.goto(path)
    await expect(page.getByRole("heading", { name: heading })).toBeVisible()
    await expect(page).toHaveURL(path)
  }
})

test("keeps a deep link through login and a retryable read failure", async ({ page, history }) => {
  const session = history.save("旧聊天", "原来的内容")
  const url = "/c/" + session.session_id
  const user = { id: "tester", username: "tester" }
  let signedIn = false
  await page.route("**/auth/me", route => route.fulfill({ status: signedIn ? 200 : 401, json: signedIn ? user : {} }))
  await page.route("**/auth/login", route => { signedIn = true; return route.fulfill({ json: user }) })
  let offline = true
  await page.route("**/sessions/" + session.session_id, route => offline ? route.fulfill({ status: 503 }) : route.fallback())
  await page.goto(url)
  await page.getByLabel("用户名").fill("tester")
  await page.getByLabel("密码").fill("test-password")
  await page.getByRole("button", { name: "登录", exact: true }).click()
  await expect(page.getByRole("alert")).toContainText("暂时无法读取")
  await expect(page).toHaveURL(url)
  offline = false
  await page.getByRole("alert").getByRole("button", { name: "重试" }).click()
  await expect(page.locator(".markdown")).toHaveText("原来的内容")
  await expect(page).toHaveURL(url)
})

test("replaces a rejected provisional chat URL and restores the draft", async ({ page }) => {
  const project = { id: crypto.randomUUID(), name: "车站" }
  await page.route("**/workspaces", route => route.fulfill({ json: [project] }))
  let reject!: () => void
  const held = new Promise<void>(resolve => { reject = resolve })
  let provisional = ""
  await page.route(turnRoute, async route => {
    provisional = sessionFrom(route)
    await held
    await route.fulfill({ status: 422, json: { detail: "无效消息" } })
  })
  await page.goto("/")
  await page.getByRole("button", { name: "在「车站」中新建聊天" }).click()
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("保留草稿")
  try {
    await page.getByRole("button", { name: "发送消息" }).click()
    await expect.poll(() => provisional).not.toBe("")
    await expect(page).toHaveURL("/g/" + project.id + "/c/" + provisional)
  } finally {
    reject()
  }
  await expect(page).toHaveURL("/g/" + project.id)
  await expect(input).toHaveValue("保留草稿")
  await page.goBack()
  await expect(page).toHaveURL("/g/" + project.id)
  await page.goBack()
  await expect(page).toHaveURL("/")
})
