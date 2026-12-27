import { expect, type Page } from "@playwright/test"
import { test, flash, turnRoute, sessionFrom } from "./chat-fixture"

async function chooseProject(page: Page, name: string) {
  const drawer = page.getByRole("button", { name: "打开历史侧栏" })
  if ((page.viewportSize()?.width ?? 1280) < 768) await drawer.click()
  const action = name === "普通聊天" ? "新对话" : `在「${name}」中新建聊天`
  await page.getByRole("button", { name: action, exact: true }).click()
  await expect(page.locator(".masthead .thread-title")).toHaveText(name === "普通聊天" ? "新对话" : name)
}

for (const mobile of [false, true]) {
  test.describe(mobile ? "mobile project navigation" : "desktop project navigation", () => {
    test.use(mobile ? { viewport: { width: 390, height: 700 }, isMobile: true, hasTouch: true } : {})

    test("filters projects by location without switching chats, uploads or normal history", async ({ page, history }) => {
      const local = { id: crypto.randomUUID(), name: "建模", execution_environment: "windows" }
      const legacy = { id: crypto.randomUUID(), name: "云端旧项目" }
      await page.route("**/workspaces", route => route.fulfill({ json: [local, legacy] }))
      await page.route("**/auth/execution-environment", route => route.fulfill({ json: {
        environment: "sandbox", windows_available: true, sandbox_available: true,
      } }))
      const original = history.save("本机聊天", "完成")
      Object.assign(original, { workspace_id: local.id })
      history.save("普通聊天示例", "上次的回复")
      const path = "/g/" + local.id + "/c/" + original.session_id
      await page.goto(path)
      await expect(page.locator(".masthead .project-location")).toHaveText("本地")
      const draft = page.getByRole("textbox", { name: "消息" })
      await draft.fill("待处理")
      if (mobile) await page.getByRole("button", { name: "打开历史侧栏" }).click()
      const nav = page.getByRole("navigation", { name: "聊天导航" })
      const filter = nav.getByRole("button", { name: "筛选项目" })
      const model = nav.getByRole("button", { name: local.name, exact: true })
      const cloud = nav.getByRole("button", { name: legacy.name, exact: true })
      await expect(model).toHaveAccessibleDescription("本地")
      await expect(cloud).toHaveAccessibleDescription("云端沙箱")
      async function select(label: string) {
        await filter.click()
        await page.getByRole("menuitemradio", { name: label }).click()
        await expect(filter).toHaveAccessibleDescription(label)
        await expect(nav.getByRole("link", { name: "普通聊天示例" })).toBeVisible()
        await expect(page).toHaveURL(path)
      }
      await select("云端项目")
      await expect(model).toHaveCount(0)
      await expect(cloud).toBeVisible()
      await expect(nav.getByRole("link", { name: "本机聊天" })).toHaveCount(0)
      await select("本地项目")
      await expect(cloud).toHaveCount(0)
      await expect(nav.getByRole("link", { name: "本机聊天" })).toHaveAttribute("aria-current", "page")
      await nav.getByRole("button", { name: "创建项目", exact: true }).click()
      const dialog = page.getByRole("dialog", { name: "创建项目" })
      await expect(dialog.getByRole("radio", { name: "本地" })).toBeChecked()
      await dialog.getByRole("button", { name: "取消" }).click()
      await select("全部项目")
      await expect(model).toBeVisible()
      await expect(cloud).toBeVisible()
      if (mobile) await nav.getByRole("button", { name: "关闭历史侧栏" }).click()
      await expect(draft).toHaveValue("待处理")
    })

    test("filters recent chats independently of project location and the next execution", async ({ page, history }) => {
      const local = history.save("本机历史", "完成")
      Object.assign(local, { last_execution_environment: "windows" })
      history.save("旧版云端历史", "完成")
      await page.goto("/c/" + local.session_id)
      await expect(page.locator(".masthead .execution-notice")).toHaveText("云端")
      const draft = page.getByRole("textbox", { name: "消息" })
      await draft.fill("保留草稿")
      if (mobile) await page.getByRole("button", { name: "打开历史侧栏" }).click()
      const nav = page.getByRole("navigation", { name: "聊天导航" })
      const filter = nav.getByRole("button", { name: "筛选普通聊天" })
      const windows = nav.getByRole("link", { name: "本机历史" })
      const cloud = nav.getByRole("link", { name: "旧版云端历史" })
      async function choose(name: string) {
        await filter.click()
        await page.getByRole("menuitemradio", { name, exact: true }).click()
        await expect(filter).toHaveAccessibleDescription(name)
      }
      await choose("云端聊天")
      await expect(cloud).toBeVisible()
      await expect(windows).toHaveCount(0)
      await choose("本地聊天")
      await expect(windows).toHaveAttribute("aria-current", "page")
      await expect(cloud).toHaveCount(0)
      await expect(nav.getByRole("button", { name: "筛选项目" })).toHaveAccessibleDescription("全部项目")
      await choose("全部聊天")
      await expect(cloud).toBeVisible()
      await expect(windows).toBeVisible()
      if (mobile) await nav.getByRole("button", { name: "关闭历史侧栏" }).click()
      await expect(draft).toHaveValue("保留草稿")
      await expect(page.locator(".masthead .execution-notice")).toHaveText("云端")
    })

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
      await recent.getByRole("link", { name: "普通对话" }).click()
      await expect(page.locator(".markdown")).toHaveText("上次的回答")
      await openNav()
      await summer.click()
      await expect(summer).toHaveAttribute("aria-expanded", "true")
      await expect(tree.getByRole("link", { name: "早期分镜" })).toBeVisible()
      await expect(recent.getByRole("group")).toHaveCount(1)
      await expect(tree.getByRole("link", { name: "普通对话" })).toHaveCount(0)
      await expect(recent.getByRole("link", { name: "普通对话" })).toHaveAttribute("aria-current", "page")
      await tree.getByRole("button", { name: "在「冬夜」中新建聊天" }).click()
      if (mobile) await expect(drawer).toBeHidden()
      await expect(input).toBeFocused()
      await expect(page.locator(".masthead .thread-title")).toHaveText("冬夜")
      await input.fill("下一幕的分镜")
      await chooseProject(page, "夏日")
      await page.reload()
      await expect(input).toHaveValue("下一幕的分镜")
      await expect(page.locator(".masthead .thread-title")).toHaveText("夏日")
      const delivery = page.waitForRequest(request => request.method() === "PUT")
      await input.press("Enter")
      expect((await delivery).postDataJSON().workspace_id).toBe(projects[0].id)
      await expect(page.locator(".markdown")).toHaveText("已收到")
      await openNav()
      await expect(tree.getByRole("group")).toHaveCount(2)
      await expect(tree.getByRole("link", { name: "下一幕的分镜" })).toHaveAttribute("aria-current", "page")
      await expect(recent.getByRole("group")).toHaveCount(1)
      await nav.getByRole("button", { name: "新对话", exact: true }).click()
      await expect(page.locator(".masthead .thread-title")).toHaveText("新对话")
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
      await expect(page).toHaveURL("/")
      await expect(input).toHaveValue("待整理的草稿")
      if (mobile) await page.getByRole("button", { name: "打开历史侧栏" }).click()
      await expect(page.getByRole("button", { name: "夏日", exact: true })).toHaveCount(0)
      await expect(page.getByRole("button", { name: "冬夜", exact: true })).toBeVisible()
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
      await expect(page.locator(".masthead .thread-title")).toHaveText("冬夜")
      if (mobile) await page.getByRole("button", { name: "打开历史侧栏" }).click()
      await expect(page.getByRole("button", { name: "冬夜", exact: true })).toHaveAttribute("aria-expanded", "true")
      await expect(page.getByRole("region", { name: "项目" }).getByRole("group")).toHaveCount(0)
      expect(attempts).toBe(2)
    })
  })
}

test("creates projects at the chosen location and remembers the default separately", async ({ page }) => {
  const projects: { id: string; name: string; execution_environment: string }[] = []
  await page.route("**/auth/execution-environment", route => route.fulfill({ json: {
    environment: "windows", windows_available: true, sandbox_available: true,
  } }))
  await page.route("**/workspaces", route => {
    if (route.request().method() === "GET") return route.fulfill({ json: projects })
    const project = { ...route.request().postDataJSON(), id: crypto.randomUUID() }
    projects.push(project)
    return route.fulfill({ status: 201, json: project })
  })
  await page.goto("/")
  const trigger = page.getByRole("button", { name: "创建项目", exact: true })
  const dialog = page.getByRole("dialog", { name: "创建项目" })
  await trigger.click()
  await expect(dialog.getByRole("radio", { name: "本地" })).toBeChecked()
  await dialog.getByRole("radio", { name: "云端沙箱" }).click()
  await dialog.getByLabel("项目名称").fill("分镜")
  await dialog.getByRole("button", { name: "创建", exact: true }).click()
  await expect(page.locator(".project-location")).toHaveText("云端")
  expect(projects[0].execution_environment).toBe("sandbox")
  await page.getByRole("button", { name: "筛选项目" }).click()
  await page.getByRole("menuitemradio", { name: "本地项目" }).click()
  await expect(page.getByText("暂无本地项目")).toBeVisible()
  await trigger.click()
  await dialog.getByLabel("项目名称").fill("模型")
  await dialog.getByRole("button", { name: "创建", exact: true }).click()
  await expect(page.locator(".project-location")).toHaveText("本地")
  expect(projects[1].execution_environment).toBe("windows")
  await expect(page.getByRole("button", { name: "模型", exact: true })).toHaveAccessibleDescription("本地")
  await page.getByRole("button", { name: "筛选项目" }).click()
  await page.getByRole("menuitemradio", { name: "全部项目" }).click()
  await chooseProject(page, "分镜")
  await expect(page.locator(".project-location")).toHaveText("云端")
  await chooseProject(page, "普通聊天")
  await expect(page.locator(".masthead .execution-notice")).toHaveText("本地")
})

test("keeps uploaded drafts in their original location and passes the project to the upload endpoint", async ({ page, history }) => {
  const local = { id: crypto.randomUUID(), name: "建模", execution_environment: "windows" }
  const other = { id: crypto.randomUUID(), name: "云端" }
  await page.route("**/workspaces", route => route.fulfill({ json: [local, other] }))
  await page.route("**/uploads/drafts?**", route => {
    const query = new URL(route.request().url()).searchParams
    expect(query.get("workspace_id")).toBe(local.id)
    expect(query.get("execution_environment")).toBe("windows")
    return route.fulfill({ status: 201, json: {
      id: crypto.randomUUID(), name: query.get("name"), size: 3, execution_environment: "windows",
    } })
  })
  await page.route(turnRoute, route => {
    const body = route.request().postDataJSON()
    const tid = new URL(route.request().url()).pathname.split("/").at(-1)!
    const detail = history.save(body.message, "已收到本机模型", flash, sessionFrom(route), tid)
    Object.assign(detail, { workspace_id: local.id })
    detail.turns[0].attachments = [{ id: body.attachment_ids[0], name: "head.glb", size: 3, execution_environment: "windows" }]
    return route.fulfill({ status: 202, json: detail })
  })
  await page.goto("/g/" + local.id)
  const file = { name: "head.glb", mimeType: "application/octet-stream", buffer: Buffer.from([0, 42, 255]) }
  await page.getByLabel("选择上传文件").setInputFiles(file)
  await expect(page.getByRole("button", { name: "移除 head.glb" })).toBeVisible()
  const send = page.getByRole("button", { name: "发送消息" })
  await chooseProject(page, other.name)
  await expect(page.getByRole("alert")).toContainText("已上传到本地")
  await expect(send).toBeDisabled()
  await page.reload()
  await expect(page.getByRole("alert")).toContainText("请切回原位置")
  await chooseProject(page, local.name)
  await expect(page.getByRole("alert")).toHaveCount(0)
  await send.click()
  await expect(page.getByText("已收到本机模型")).toBeVisible()
  await page.getByLabel("选择上传文件").setInputFiles({ ...file, name: "other.glb" })
  await expect(page.getByRole("button", { name: "移除 other.glb" })).toBeVisible()
})

test("does not send an in-flight local project upload to a newly selected cloud project", async ({ page }) => {
  const local = { id: crypto.randomUUID(), name: "本地建模", execution_environment: "windows" }
  const cloud = { id: crypto.randomUUID(), name: "云端项目", execution_environment: "sandbox" }
  await page.route("**/workspaces", route => route.fulfill({ json: [local, cloud] }))
  let finish!: () => void
  const delayed = new Promise<void>(resolve => { finish = resolve })
  const uploads: string[] = []
  await page.route("**/uploads/drafts?**", async route => {
    const query = new URL(route.request().url()).searchParams
    uploads.push(String(query.get("workspace_id")))
    await delayed
    await route.fulfill({ status: 201, json: {
      id: crypto.randomUUID(), name: "pending.glb", size: 3, execution_environment: "windows",
    } })
  })
  await page.goto("/g/" + local.id)
  await page.getByLabel("选择上传文件").setInputFiles({
    name: "pending.glb", mimeType: "application/octet-stream", buffer: Buffer.from([0, 42, 255]),
  })
  try {
    await expect.poll(() => uploads).toEqual([local.id])
    await chooseProject(page, cloud.name)
  } finally {
    finish()
  }
  await expect(page.getByRole("alert")).toContainText("已上传到本地")
  await expect(page.getByRole("button", { name: "发送消息" })).toBeDisabled()
  expect(uploads).toEqual([local.id])
})

test("keeps the project draft when its destination changes and reloads from the URL", async ({ page }) => {
  const summer = { id: crypto.randomUUID(), name: "夏日" }
  const winter = { id: crypto.randomUUID(), name: "冬夜" }
  await page.route("**/workspaces", route => route.fulfill({ json: [summer, winter] }))
  await page.goto("/g/" + summer.id)
  const input = page.getByRole("textbox", { name: "消息" })
  await input.fill("修订的草稿")
  await chooseProject(page, "冬夜")
  await expect(page).toHaveURL("/g/" + winter.id)
  await page.reload()
  await expect(input).toHaveValue("修订的草稿")
  await expect(page.locator(".masthead .thread-title")).toHaveText("冬夜")
})

test("keeps uploads available during a sandbox lease and refreshes ordinary chat files on mobile", async ({
  page, history,
}) => {
  const chat = history.save("检查会话文件", "完成")
  const base = "/sessions/" + chat.session_id
  await page.setViewportSize({ width: 320, height: 700 })
  let busy = true
  await page.route(base + "/files?**", route => busy
    ? route.fulfill({ status: 409, json: { detail: "沙箱正在使用工作区。" } })
    : route.fulfill({ json: [
      { name: "memory", kind: "directory" }, { name: "user_upload", kind: "directory" },
      { name: "检查.md", kind: "file" },
    ] }))
  await page.route(base + "/uploads", route => route.fulfill({ json: [
    { id: crypto.randomUUID(), name: "原始模型.glb", size: 10 },
  ] }))
  await page.goto("/c/" + chat.session_id)
  await page.getByRole("button", { name: "查看本对话文件" }).click()
  const panel = page.getByRole("dialog", { name: "本对话文件" })
  await expect(panel.getByRole("alert")).toHaveText("沙箱正在使用工作区。")
  const download = panel.getByRole("link", { name: "下载 原始模型.glb" })
  const uploads = panel.getByRole("button", { name: "user_upload 上传原件", exact: true })
  await expect(download).toHaveCount(0)
  await expect(uploads.getByText("上传原件", { exact: true })).toBeInViewport({ ratio: 1 })
  await expect(uploads).not.toHaveAttribute("aria-expanded")
  await uploads.click()
  await expect(panel.getByText("user_upload", { exact: true })).toBeVisible()
  await expect(download).toBeVisible()
  await expect(panel.getByRole("alert")).toHaveCount(0)
  await expect(uploads).toHaveCount(0)
  const back = panel.getByRole("button", { name: "上一级目录" })
  await expect(back).toBeInViewport({ ratio: 1 })
  await back.click()
  await expect(panel.getByRole("alert")).toHaveText("沙箱正在使用工作区。")
  await expect(download).toBeHidden()
  busy = false
  await panel.getByRole("button", { name: "刷新文件" }).click()
  await expect(panel.getByRole("button", { name: "检查.md" })).toBeVisible()
  await expect(panel.getByRole("button", { name: "memory" })).toHaveCount(0)
  await uploads.click()
  await expect(panel.getByRole("button", { name: "检查.md" })).toHaveCount(0)
  await expect(download).toBeVisible()
  await expect(panel.getByRole("button", { name: "刷新文件" })).toBeInViewport({ ratio: 1 })
  await expect(panel.getByRole("button", { name: "上传文件" })).toBeInViewport({ ratio: 1 })
})

test("previews project memory with the existing read-only file panel", async ({ page, history }) => {
  const project = { id: crypto.randomUUID(), name: "动画项目" }
  const session = history.save("记住帧率", "已保存记忆")
  Object.assign(session, { workspace_id: project.id })
  await page.route("**/workspaces", route => route.fulfill({ json: [project] }))
  await page.route("**/workspaces/" + project.id + "/files?*", route => {
    expect(route.request().method()).toBe("GET")
    const path = new URL(route.request().url()).searchParams.get("path")
    return route.fulfill({ json: path === "memory" ? [{ name: "MEMORY.md", kind: "file" }] : [{ name: "memory", kind: "directory" }] })
  })
  await page.route("**/workspaces/" + project.id + "/file?*", route => {
    expect(route.request().method()).toBe("GET")
    expect(new URL(route.request().url()).searchParams.get("path")).toBe("memory/MEMORY.md")
    return route.fulfill({ json: { content: "- [动画规范](animation.md)：帧率。", version: "v1" } })
  })
  await page.goto("/g/" + project.id + "/c/" + session.session_id)
  await page.getByRole("button", { name: "查看项目文件" }).click()
  const panel = page.getByRole("dialog", { name: "项目文件" })
  await panel.getByRole("button", { name: "memory 项目记忆", exact: true }).click()
  await panel.getByRole("button", { name: "MEMORY.md", exact: true }).click()
  await expect(panel.getByLabel("文件正文")).toHaveText("- [动画规范](animation.md)：帧率。")
  await expect(panel.getByRole("textbox")).toHaveCount(0)
  await expect(panel.getByRole("button", { name: /编辑|删除|保存/ })).toHaveCount(0)
  await panel.getByRole("button", { name: "关闭项目文件" }).click()
  const entry = page.getByRole("group", { name: "记住帧率", exact: true })
  await entry.hover()
  await entry.getByRole("button", { name: "对话选项" }).click()
  await page.getByRole("menuitem", { name: "删除对话" }).click()
  await expect(page.getByRole("alertdialog")).toHaveAccessibleDescription(
    "将永久删除「记住帧率」。项目文件、上传原件和项目记忆会保留。",
  )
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
  await expect(page.locator(".masthead .thread-title")).toHaveText("项目 B")
  await expect(input).toHaveValue("项目 B 草稿")
  await page.getByRole("button", { name: "项目 A", exact: true }).click()
  const original = page.getByRole("link", { name: "给项目 A 的消息" })
  await original.click()
  await expect(original).toHaveAttribute("aria-current", "page")
  await expect(page.locator(".markdown")).toHaveText("已保存")
})
