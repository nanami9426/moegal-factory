import { expect, type Page } from "@playwright/test"
import { test, flash, turnRoute, sessionFrom } from "./chat-fixture"

async function chooseProject(page: Page, name: string) {
  await page.getByRole("button", { name: /^选择项目，当前为/ }).click()
  await page.getByRole("menuitemradio", { name, exact: true }).click()
  await expect(page.getByRole("button", { name: `选择项目，当前为 ${name}` })).toBeVisible()
}

for (const mobile of [false, true]) {
  test.describe(mobile ? "mobile project navigation" : "desktop project navigation", () => {
    test.use(mobile ? { viewport: { width: 390, height: 700 }, isMobile: true, hasTouch: true } : {})

    test("groups chats and sends the current draft to the selected project", async ({ page, history }) => {
      const projects = [{ id: crypto.randomUUID(), name: "夏日" }, { id: crypto.randomUUID(), name: "冬夜" }]
      await page.route("**/workspaces", route => route.fulfill({ json: projects }))
      await page.route(turnRoute, route => history.reply(route, "已收到"))
      history.save("普通对话", "上次的回答")
      Object.assign(history.save("早期分镜", "上次的分镜"), { workspace_id: projects[0].id })
      await page.goto("/")
      const drawer = page.getByRole("dialog", { name: "聊天历史" })
      async function openNav() {
        if (mobile) await page.getByRole("button", { name: "打开历史侧栏" }).click()
      }
      const nav = page.getByRole("navigation", { name: "聊天导航" })
      const recent = nav.getByRole("region", { name: "最近" })
      const tree = nav.getByRole("region", { name: "项目" })
      const summer = tree.getByRole("button", { name: "夏日", exact: true })
      const input = page.getByRole("textbox", { name: "消息" })

      await openNav()
      await recent.getByRole("button", { name: "普通对话" }).click()
      await expect(page.locator(".markdown")).toHaveText("上次的回答")
      await openNav()
      await summer.click()
      await expect(summer).toHaveAttribute("aria-expanded", "true")
      await expect(tree.getByRole("button", { name: "早期分镜" })).toBeVisible()
      await expect(recent.getByRole("group")).toHaveCount(1)
      await expect(tree.getByRole("button", { name: "普通对话" })).toHaveCount(0)
      await expect(recent.getByRole("button", { name: "普通对话" })).toHaveAttribute("aria-current", "page")
      await tree.getByRole("button", { name: "在「冬夜」中新建聊天" }).click()
      if (mobile) await expect(drawer).toBeHidden()
      await expect(input).toBeFocused()
      await expect(page.getByRole("button", { name: "选择项目，当前为 冬夜" })).toBeVisible()
      await input.fill("下一幕的分镜")
      await chooseProject(page, "普通聊天")
      await chooseProject(page, "夏日")
      await page.reload()
      await expect(input).toHaveValue("下一幕的分镜")
      await expect(page.getByRole("button", { name: "选择项目，当前为 夏日" })).toBeVisible()
      const delivery = page.waitForRequest(request => request.method() === "PUT")
      await input.press("Enter")
      expect((await delivery).postDataJSON().workspace_id).toBe(projects[0].id)
      await expect(page.locator(".markdown")).toHaveText("已收到")
      await openNav()
      await expect(tree.getByRole("group")).toHaveCount(2)
      await expect(tree.getByRole("button", { name: "下一幕的分镜" })).toHaveAttribute("aria-current", "page")
      await expect(recent.getByRole("group")).toHaveCount(1)
      await nav.getByRole("button", { name: "新对话", exact: true }).click()
      await expect(page.getByRole("button", { name: "选择项目，当前为 普通聊天" })).toBeVisible()
    })

    test("removes the selected project through More and preserves the unsent draft", async ({ page }) => {
      const project = { id: crypto.randomUUID(), name: "夏日" }
      const other = { id: crypto.randomUUID(), name: "冬夜" }
      let attempts = 0
      let removed = false
      await page.route("**/workspaces", route => route.fulfill({ json: removed ? [other] : [project, other] }))
      await page.route("**/workspaces/" + project.id, route => {
        expect(route.request().method()).toBe("DELETE")
        if (++attempts === 1) return route.fulfill({ status: 503 })
        removed = true
        return route.fulfill({ status: 204 })
      })
      await page.goto("/")
      await chooseProject(page, project.name)
      const input = page.getByRole("textbox", { name: "消息" })
      await input.fill("待整理的草稿")
      if (mobile) await page.getByRole("button", { name: "打开历史侧栏" }).click()
      const more = page.getByRole("button", { name: "「夏日」的更多选项" })
      const newChat = page.getByRole("button", { name: "在「夏日」中新建聊天" })
      expect((await more.boundingBox())!.x).toBeLessThan((await newChat.boundingBox())!.x)
      const dialog = page.getByRole("alertdialog", { name: "移除项目？" })
      await more.click()
      await page.getByRole("menuitem", { name: "移除项目" }).click()
      await expect(dialog).toHaveAccessibleDescription("「夏日」及其所有聊天和工作区文件将被永久删除，无法恢复。")
      await expect(dialog.getByRole("button", { name: "取消" })).toBeFocused()
      await dialog.getByRole("button", { name: "取消" }).click()
      await expect(more).toBeFocused()
      expect(attempts).toBe(0)
      await more.click()
      await page.getByRole("menuitem", { name: "移除项目" }).click()
      await dialog.getByRole("button", { name: "永久删除" }).click()
      await expect(dialog.getByRole("alert")).toContainText("移除失败")
      await dialog.getByRole("button", { name: "永久删除" }).click()
      await expect(dialog).toBeHidden()
      await expect(more).toHaveCount(0)
      const drawer = page.getByRole("dialog", { name: "聊天历史" })
      if (mobile && await drawer.isVisible()) await page.keyboard.press("Escape")
      const picker = page.getByRole("button", { name: "选择项目，当前为 普通聊天" })
      await expect(input).toHaveValue("待整理的草稿")
      await picker.click()
      await expect(page.getByRole("menuitemradio", { name: "夏日" })).toHaveCount(0)
      await expect(page.getByRole("menuitemradio", { name: "冬夜" })).toBeVisible()
      expect(attempts).toBe(2)
    })

    test("cancels and retries project creation without losing the draft or focus", async ({ page }) => {
      const projects: { id: string; name: string }[] = []
      let attempts = 0
      await page.route("**/workspaces", route => {
        if (route.request().method() === "GET") return route.fulfill({ json: projects })
        if (++attempts === 1) return route.fulfill({ status: 503, json: {} })
        const project = { id: crypto.randomUUID(), name: route.request().postDataJSON().name }
        projects.push(project)
        return route.fulfill({ status: 201, json: project })
      })
      await page.goto("/")
      const input = page.getByRole("textbox", { name: "消息" })
      await input.fill("待整理的故事")
      if (mobile) await page.getByRole("button", { name: "打开历史侧栏" }).click()
      const trigger = page.getByRole("button", { name: "创建项目", exact: true })
      await trigger.click()
      const dialog = page.getByRole("dialog", { name: "创建项目" })
      const name = dialog.getByRole("textbox", { name: "项目名称" })
      await expect(name).toBeFocused()
      await page.keyboard.press("Escape")
      await expect(dialog).toBeHidden()
      await expect(trigger).toBeFocused()
      await trigger.click()
      const createButton = dialog.getByRole("button", { name: "创建", exact: true })
      await expect(createButton).toBeDisabled()
      await name.fill(" 冬夜 ")
      await createButton.click()
      await expect(dialog.getByRole("alert")).toContainText("创建失败")
      await expect(name).toHaveValue(" 冬夜 ")
      await createButton.click()
      await expect(dialog).toBeHidden()
      await expect(input).toBeFocused()
      await expect(input).toHaveValue("待整理的故事")
      await expect(page.getByRole("button", { name: "选择项目，当前为 冬夜" })).toBeVisible()
      if (mobile) await page.getByRole("button", { name: "打开历史侧栏" }).click()
      await expect(page.getByRole("button", { name: "冬夜", exact: true })).toHaveAttribute("aria-expanded", "true")
      await expect(page.getByRole("region", { name: "项目" }).getByRole("group")).toHaveCount(0)
      expect(attempts).toBe(2)
    })
  })
}

test("restores an older project draft and keeps the edited text when its destination changes", async ({ page }) => {
  const summer = { id: crypto.randomUUID(), name: "夏日" }
  const winter = { id: crypto.randomUUID(), name: "冬夜" }
  await page.route("**/workspaces", route => route.fulfill({ json: [summer, winter] }))
  await page.goto("/")
  await expect(page.getByRole("textbox", { name: "消息" })).toBeVisible()
  await page.evaluate(([summer, winter]) => {
    sessionStorage.setItem("moegal.chat.v3.tester", JSON.stringify({
      sessionId: null, workspaceId: summer, drafts: { ["project:" + summer]: "夏日旧稿", ["project:" + winter]: "冬夜旧稿" },
    }))
  }, [summer.id, winter.id])
  await page.reload()
  const input = page.getByRole("textbox", { name: "消息" })
  await expect(input).toHaveValue("夏日旧稿")
  await input.fill("修订的草稿")
  await chooseProject(page, "冬夜")
  await page.reload()
  await expect(input).toHaveValue("修订的草稿")
  await expect(page.getByRole("button", { name: "选择项目，当前为 冬夜" })).toBeVisible()
})

test("replays a pending first turn in its original project after switching projects and reloading", async ({ page, history }) => {
  const a = crypto.randomUUID()
  const b = crypto.randomUUID()
  await page.route("**/workspaces", route => route.fulfill({ json: [{ id: a, name: "项目 A" }, { id: b, name: "项目 B" }] }))
  const deliveries: { url: string; workspace: string }[] = []
  await page.route(turnRoute, route => {
    const body = route.request().postDataJSON()
    deliveries.push({ url: route.request().url(), workspace: body.workspace_id })
    if (deliveries.length === 1) return route.abort()
    const saved = history.save(body.message, "已保存", flash, sessionFrom(route), deliveries[0].url.split("/").pop()!)
    Object.assign(saved, { workspace_id: a })
    return route.fulfill({ status: 202, json: saved })
  })

  await page.goto("/")
  const input = page.getByRole("textbox", { name: "消息" })
  await chooseProject(page, "项目 A")
  await input.fill("给项目 A 的消息")
  await input.press("Enter")
  await expect(page.getByRole("alert")).toContainText("送达")
  await page.getByRole("button", { name: "在「项目 B」中新建聊天" }).click()
  await input.fill("项目 B 草稿")
  await page.reload()
  await expect.poll(() => deliveries.length).toBeGreaterThan(1)
  expect(deliveries[0].workspace).toBe(a)
  for (const delivery of deliveries) expect(delivery).toEqual(deliveries[0])
  await expect(page.getByRole("button", { name: "选择项目，当前为 项目 B" })).toBeVisible()
  await expect(input).toHaveValue("项目 B 草稿")
  await page.getByRole("button", { name: "项目 A", exact: true }).click()
  const original = page.getByRole("button", { name: "给项目 A 的消息" })
  await original.click()
  await expect(original).toHaveAttribute("aria-current", "page")
  await expect(page.locator(".markdown")).toHaveText("已保存")
})
