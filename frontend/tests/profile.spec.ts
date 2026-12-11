import { expect, type Page } from "@playwright/test"
import { test, turnRoute, sessionFrom } from "./chat-fixture"

async function openProfile(page: Page, username = "Tester"): Promise<void> {
  await page.getByRole("button", { name: `账号菜单（${username}）` }).click()
  await page.getByRole("menuitem", { name: "个人资料" }).click()
  await expect(page).toHaveURL("/profile")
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
}

test("keeps the sidebar and returns to the original project chat with its draft", async ({ page, history }) => {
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
  await expect(nav).toBeHidden()
  await page.getByRole("button", { name: "展开历史侧栏" }).click()
  await expect(nav.getByRole("link", { name: session.title })).toBeVisible()
  await expect(nav.getByRole("link", { name: session.title })).not.toHaveAttribute("aria-current", "page")
  await page.goBack()
  await expect(page).toHaveURL(chatUrl)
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
  await expect(page).toHaveURL("/profile")
  await expectProfile(page, username)
  expect(await page.locator(".profile-main").evaluate(el => el.scrollWidth)).toBeLessThanOrEqual(
    await page.locator(".profile-main").evaluate(el => el.clientWidth),
  )
  await page.getByRole("button", { name: "返回聊天" }).click()
  await expect(page).toHaveURL("/")
  await page.getByRole("button", { name: "打开历史侧栏" }).click()
  await openProfile(page, username)
  await page.getByRole("button", { name: "打开历史侧栏" }).click()
  await page.getByRole("button", { name: `账号菜单（${username}）` }).click()
  await page.getByRole("menuitem", { name: "退出登录" }).click()
  await expect(page.getByRole("heading", { name: "登录", exact: true })).toBeVisible()
  await expect(page.getByRole("main", { name: "基本信息" })).toHaveCount(0)
})

test("does not interrupt a submission when navigating to the profile", async ({ page, history }) => {
  let release!: () => void
  const held = new Promise<void>(resolve => { release = resolve })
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
  } finally {
    release()
  }
  await expect(page.getByRole("link", { name: "提交中的消息" })).toBeVisible()
  await page.getByRole("button", { name: "返回聊天" }).click()
  await expect(page).toHaveURL("/c/" + sessionId)
  await expect(page.locator(".markdown")).toHaveText("已经完成")
  expect(submissions).toBe(1)
})
