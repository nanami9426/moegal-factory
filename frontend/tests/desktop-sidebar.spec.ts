import { expect, type Page } from "@playwright/test"
import { flash, test } from "./chat-fixture"

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => {
    Object.defineProperty(window, "isTauri", { value: true })
    // 用当前页面独立的剪贴板记录验证复制目标，避免并行测试互相覆盖真实剪贴板。
    Object.defineProperty(navigator.clipboard, "writeText", {
      value: async (text: string) => sessionStorage.setItem("test.copied", text),
    })
  })
})

test("a second right click switches from conversation to project without activating either", async ({ page, history }) => {
  const project = { id: crypto.randomUUID(), name: "场景" }
  await page.route("**/workspaces", route => route.fulfill({ json: [project] }))
  history.save("概念设计", "完成")
  await page.goto("/")
  const row = page.getByRole("button", { name: project.name, exact: true })
  await expect(row).toBeVisible()
  const box = (await row.boundingBox())!
  await page.getByRole("link", { name: "概念设计" }).click({ button: "right" })
  await expect(page.getByRole("menu", { name: "对话操作" })).toBeVisible()
  await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2, { button: "right" })
  await expect(page.getByRole("menu", { name: "项目操作" })).toBeVisible()
  await expect(page.getByRole("menu", { name: "对话操作" })).toHaveCount(0)
  await page.keyboard.press("Escape")
  await expect(row).toHaveAttribute("aria-expanded", "false")
  await expect(page).toHaveURL("/")
})

test("a conversation context menu acts on the clicked row without navigating", async ({ page, history }) => {
  const active = history.save("当前聊天", "已打开")
  const other = history.save("另一段聊天", "未打开")
  const path = "/c/" + active.session_id
  await page.goto(path)
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("保留当前草稿")
  const row = page.getByRole("link", { name: other.title, exact: true })
  await row.click({ button: "right" })
  await expect(page).toHaveURL(path)
  await page.getByRole("menuitem", { name: "复制对话名称" }).click()
  await expect.poll(() => page.evaluate(() => sessionStorage.getItem("test.copied"))).toBe(other.title)
  await row.click({ button: "right" })
  await page.getByRole("menuitem", { name: "重命名" }).click()
  const editor = page.getByRole("textbox", { name: "对话名称" })
  await expect(editor).toBeFocused()
  await editor.fill("右键改名")
  await editor.press("Enter")
  const renamed = page.getByRole("link", { name: "右键改名" })
  await renamed.click({ button: "right" })
  await page.getByRole("menuitem", { name: "删除对话" }).click()
  const confirmation = page.getByRole("alertdialog", { name: "删除对话？" })
  await expect(confirmation).toContainText("右键改名")
  await confirmation.getByRole("button", { name: "取消" }).click()
  expect(history.sessions.has(other.session_id)).toBe(true)
  await renamed.hover()
  await renamed.locator("..").getByRole("button", { name: "对话选项" }).click()
  await page.getByRole("menuitem", { name: "删除对话" }).click()
  await confirmation.getByRole("button", { name: "删除", exact: true }).click()
  await expect(renamed).toHaveCount(0)
  await expect(page).toHaveURL(path)
  await expect(input).toHaveValue("保留当前草稿")
})

test("a project context menu preserves the current chat and confirms removal", async ({ page, history }) => {
  const project = { id: crypto.randomUUID(), name: "美术素材", execution_environment: "windows" }
  const session = history.save("原项目聊天", "回答")
  Object.assign(session, { workspace_id: project.id })
  const path = "/g/" + project.id + "/c/" + session.session_id
  let removed = false
  await page.route("**/workspaces", route => route.fulfill({ json: removed ? [] : [project] }))
  await page.route("**/workspaces/" + project.id + "/files?**", route => route.fulfill({ json: [] }))
  await page.route("**/workspaces/" + project.id, route => {
    expect(route.request().method()).toBe("DELETE")
    removed = true
    return route.fulfill({ status: 204 })
  })
  await page.goto(path)
  await expect(page.locator(".markdown")).toHaveText("回答")
  const row = page.getByRole("button", { name: project.name, exact: true })
  await row.click({ button: "right" })
  await page.getByRole("menuitem", { name: "复制项目名称" }).click()
  await expect.poll(() => page.evaluate(() => sessionStorage.getItem("test.copied"))).toBe(project.name)
  await row.click({ button: "right" })
  await page.getByRole("menuitem", { name: "查看项目文件" }).click()
  const panel = page.getByRole("dialog", { name: "项目文件" })
  await expect(panel).toContainText("暂无其他文件")
  await panel.getByRole("button", { name: "关闭项目文件" }).click()
  await expect(page).toHaveURL(path)
  await row.click({ button: "right" })
  await page.getByRole("menuitem", { name: "移除项目" }).click()
  const confirm = page.getByRole("alertdialog", { name: "移除项目？" })
  await expect(confirm).toContainText("所有聊天和工作区文件将被永久删除")
  expect(removed).toBe(false)
  await confirm.getByRole("button", { name: "永久删除" }).click()
  await expect(row).toHaveCount(0)
  expect(removed).toBe(true)
})

async function dualAccounts(page: Page) {
  await page.route("**/auth/runtime", route => route.fulfill({ json: { mode: "local", cloud_configured: true } }))
  await page.route("**/api/local/auth/local-session", route => route.fulfill({ json: { id: "local", username: "本机" } }))
  await page.route("**/api/cloud/auth/me", route => route.fulfill({ json: { id: "cloud", username: "云端" } }))
  await page.route("**/api/*/models", route => route.fulfill({ json: { default_model: flash.id, models: [flash] } }))
}

test("keeps other projects expanded when opening chats within and across accounts", async ({ page }) => {
  await dualAccounts(page)
  const shared = crypto.randomUUID()
  for (const source of ["local", "cloud"]) {
    const projects = source === "local" ? [
      { id: shared, name: "本机角色", execution_environment: "windows" },
      { id: crypto.randomUUID(), name: "本机场景", execution_environment: "windows" },
    ] : [{ id: shared, name: "云端角色", execution_environment: "sandbox" }]
    const sessions = projects.map(project => ({
      session_id: crypto.randomUUID(), workspace_id: project.id, title: project.name + "的聊天",
      updated_at: new Date().toISOString(), title_pending: false,
    }))
    const base = "**/api/" + source
    await page.route(base + "/workspaces", route => route.fulfill({ json: projects }))
    await page.route(base + "/sessions", route => route.fulfill({ json: { sessions } }))
    for (const session of sessions) {
      await page.route(base + "/sessions/" + session.session_id, route => route.fulfill({ json: {
        ...session, turns: [{ id: crypto.randomUUID(), model: flash, user: "提问", assistant: session.title + "内容" }],
      } }))
    }
  }
  await page.goto("/")
  const project = (name: string) => page.getByRole("button", { name, exact: true })
  const chat = (name: string) => page.getByRole("link", { name: name + "的聊天", exact: true })
  const names = ["本机角色", "本机场景", "云端角色"]
  for (const name of names) await project(name).click()
  for (const target of names) {
    await chat(target).click()
    await expect(page.locator(".markdown")).toHaveText(target + "的聊天内容")
    for (const name of names) await expect(project(name)).toHaveAttribute("aria-expanded", "true")
  }
  await project("本机场景").click()
  await chat("本机角色").click()
  await expect(page.locator(".markdown")).toHaveText("本机角色的聊天内容")
  await expect(project("本机场景")).toHaveAttribute("aria-expanded", "false")
  await expect(chat("云端角色")).toBeVisible()
  await page.goBack()
  await expect(page.locator(".markdown")).toHaveText("云端角色的聊天内容")
  await expect(chat("本机角色")).toBeVisible()
  await expect(project("本机场景")).toHaveAttribute("aria-expanded", "false")
})

test("opens files from the right account even when two projects have the same ID", async ({ page }) => {
  const id = crypto.randomUUID()
  await dualAccounts(page)
  const requests: string[] = []
  for (const source of ["local", "cloud"]) {
    const local = source === "local"
    const project = { id, name: local ? "本机项目" : "云端项目", execution_environment: local ? "windows" : "sandbox" }
    const url = "**/api/" + source + "/workspaces"
    await page.route(url, route => route.fulfill({ json: [project] }))
    await page.route(url + "/" + id + "/files?**", route => {
      requests.push(source)
      return route.fulfill({ json: [{ kind: "file", name: project.name + ".txt" }] })
    })
  }
  await page.goto("/")
  const local = page.getByRole("button", { name: "本机项目", exact: true })
  const cloud = page.getByRole("button", { name: "云端项目", exact: true })
  await local.click({ button: "right" })
  await expect(page.getByRole("menu", { name: "项目操作" })).toBeVisible()
  await page.keyboard.press("Escape")
  await expect(local).toHaveAttribute("aria-expanded", "false")
  await local.click({ button: "right" })
  await page.getByRole("menuitem", { name: "在此项目中新建对话" }).click()
  await expect(page.locator(".masthead .thread-title")).toHaveText("本机项目")
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("本机项目草稿")
  await cloud.click({ button: "right" })
  await expect(page.locator(".masthead .thread-title")).toHaveText("本机项目")
  await page.getByRole("menuitem", { name: "查看项目文件" }).click()
  const panel = page.getByRole("dialog", { name: "项目文件" })
  await expect(panel).toContainText("云端项目.txt")
  expect(requests).not.toContain("local")
  await panel.getByRole("button", { name: "关闭项目文件" }).click()
  await page.reload()
  await expect(page.locator(".masthead .thread-title")).toHaveText("云端项目")
  await expect(panel).toHaveCount(0)
  await page.goBack()
  await expect(page.locator(".masthead .thread-title")).toHaveText("本机项目")
  await expect(input).toHaveValue("本机项目草稿")
})
