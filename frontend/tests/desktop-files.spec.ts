import { expect, type Locator, type Page } from "@playwright/test"
import { test } from "./chat-fixture"

const readOnly = { read: true, download: true, create: false, rename: false, move: false, copy: false, delete: false }

function entry(name: string, directory = false) {
  return {
    name, kind: directory ? "directory" : "file", role: "regular", size: directory ? null : 14, version: "f-42",
    permissions: { read: true, download: !directory, create: directory, rename: true, move: true, copy: true, delete: true },
  }
}

async function desktop(page: Page): Promise<void> {
  await page.addInitScript(() => {
    Object.defineProperty(window, "isTauri", { value: true })
    Object.defineProperty(navigator.clipboard, "writeText", {
      value: async (text: string) => { document.body.dataset.copied = text },
    })
  })
}

async function files(page: Page, id: string): Promise<Locator> {
  await page.goto("/c/" + id)
  await page.getByRole("button", { name: "查看本对话文件" }).click()
  return page.getByRole("dialog", { name: "本对话文件" })
}

function option(page: Page, label: string): Locator {
  return page.getByRole("menuitem", { name: label, exact: true })
}

async function blank(panel: Locator): Promise<void> {
  await panel.locator(".file-body").click({ button: "right", position: { x: 5, y: 8 } })
}

test("file and folder menus share permission checks, versioned dialogs and workspace-relative paths", async ({
  page, history,
}) => {
  await desktop(page)
  const chat = history.save("整理角色", "已完成")
  const base = "/sessions/" + chat.session_id
  const name = "角色 #1.txt"
  const mutations: unknown[] = []
  const directory = entry("人物", true)
  let reads = 0
  await page.route(base + "/files?**", route => {
    reads++
    const params = new URL(route.request().url()).searchParams
    expect(params.get("execution_environment")).toBe("sandbox")
    return route.fulfill({ json: params.get("path") ? [entry(name)] : [directory] })
  })
  await page.route(base + "/file?**", route => route.fulfill({ json: { content: "人物设定内容" } }))
  await page.route(base + "/file-operations?**", route => {
    expect(new URL(route.request().url()).searchParams.get("execution_environment")).toBe("sandbox")
    mutations.push(route.request().postDataJSON())
    return route.fulfill({ status: 204 })
  })
  await page.route(base + "/download?**", route => {
    const params = new URL(route.request().url()).searchParams
    expect(params.get("path")).toBe("人物/" + name)
    expect(params.get("execution_environment")).toBe("sandbox")
    return route.fulfill({ contentType: "application/octet-stream", body: "asset" })
  })

  const panel = await files(page, chat.session_id)
  const folder = panel.getByRole("button", { name: "人物", exact: true })
  await folder.click({ button: "right" })
  await expect(page.getByRole("menuitem")).toHaveText(["打开", "复制相对路径", "重命名", "移动", "复制", "删除"])
  await expect(page.locator(".file-path")).toHaveText("对话根目录")
  await option(page, "打开").click()
  const file = panel.getByRole("button", { name, exact: true })
  await file.click({ button: "right" })
  await expect(page.getByRole("menuitem")).toHaveText(["预览", "下载", "复制相对路径", "重命名", "移动", "复制", "删除"])
  await option(page, "复制相对路径").click()
  await expect(page.locator("body")).toHaveAttribute("data-copied", "人物/" + name)
  await file.click({ button: "right" })
  const download = page.waitForEvent("download")
  await option(page, "下载").click()
  expect((await download).suggestedFilename()).toBe(name)
  await file.click({ button: "right" })
  await option(page, "预览").click()
  await expect(panel.getByLabel("文件正文")).toHaveText("人物设定内容")
  await panel.getByRole("button", { name: "上一级目录" }).click()
  await file.click({ button: "right" })
  await option(page, "删除").click()
  const confirm = page.getByRole("dialog", { name: "删除文件？" })
  await expect(confirm).toContainText("人物/" + name)
  await confirm.getByRole("button", { name: "取消" }).click()
  expect(mutations).toEqual([])
  await file.click({ button: "right" })
  await option(page, "重命名").click()
  const rename = page.getByRole("dialog", { name: "重命名" })
  await rename.getByLabel("新名称").fill("主角.txt")
  await rename.getByRole("button", { name: "确认重命名" }).click()
  await expect(rename).toHaveCount(0)
  expect(mutations).toEqual([{
    action: "rename", path: "人物/" + name, destination: "人物/主角.txt", expected_version: "f-42",
  }])

  await blank(panel)
  await expect(page.getByRole("menuitem")).toHaveText(["新建文件夹", "添加文件", "刷新文件列表"])
  await option(page, "新建文件夹").click()
  const create = page.getByRole("dialog", { name: "新建文件夹" })
  await expect(create).toContainText("所在目录 · 人物")
  await create.getByRole("button", { name: "取消" }).click()
  await blank(panel)
  const pick = page.waitForEvent("filechooser")
  await option(page, "添加文件").click()
  const chooser = await pick
  expect(await chooser.element().getAttribute("aria-label")).toBe("选择要添加的文件")
  await chooser.setFiles([])
  await blank(panel)
  const initial = reads
  await option(page, "刷新文件列表").click()
  await expect.poll(() => reads).toBeGreaterThan(initial)
})

test("read-only memory and restricted project files cannot inherit the writable directory menu", async ({ page }) => {
  await desktop(page)
  const project = { id: crypto.randomUUID(), name: "本机项目", execution_environment: "windows" }
  const base = "/workspaces/" + project.id
  await page.route("/workspaces", route => route.fulfill({ json: [project] }))
  await page.route(base + "/files?**", route => {
    const path = new URL(route.request().url()).searchParams.get("path")
    return route.fulfill({ json: path ? [
      { ...entry("MEMORY.md"), role: "memory", permissions: readOnly },
    ] : [
      { ...entry("memory", true), role: "memory", permissions: { ...readOnly, download: false } },
      { ...entry("锁定.bin"), permissions: { ...readOnly, download: false, copy: true } },
    ] })
  })
  await page.goto("/g/" + project.id)
  await page.getByRole("button", { name: "查看项目文件" }).click()
  const panel = page.getByRole("dialog", { name: "项目文件" })
  await panel.getByRole("button", { name: "锁定.bin" }).click({ button: "right" })
  await expect(page.getByRole("menuitem")).toHaveText(["预览", "复制相对路径", "复制"])
  await page.keyboard.press("Escape")
  await panel.getByRole("button", { name: "更多操作" }).click()
  await expect(page.getByRole("menuitem")).toHaveText(["复制"])
  await page.keyboard.press("Escape")
  await panel.getByRole("button", { name: "memory 项目记忆" }).click({ button: "right" })
  await expect(page.getByRole("menuitem")).toHaveText(["打开", "复制相对路径"])
  await option(page, "打开").click()
  await panel.getByRole("button", { name: "MEMORY.md" }).click({ button: "right" })
  await expect(page.getByRole("menuitem")).toHaveText(["预览", "下载", "复制相对路径"])
  await page.keyboard.press("Escape")
  await blank(panel)
  await expect(page.getByRole("menuitem")).toHaveText(["刷新文件列表"])
})

test("right-clicking another file targets it immediately without previewing either one", async ({ page, history }) => {
  await desktop(page)
  const chat = history.save("连续右键", "完成")
  await page.route("/sessions/" + chat.session_id + "/files?**", route => route.fulfill({
    json: [entry("第一份.md"), entry("第二份.md")],
  }))
  const panel = await files(page, chat.session_id)
  const first = panel.getByRole("button", { name: "第一份.md" })
  await expect(first).toBeVisible()
  const target = (await first.boundingBox())!
  await panel.getByRole("button", { name: "第二份.md" }).click({ button: "right" })
  await expect(option(page, "复制相对路径")).toBeVisible()
  await page.mouse.click(target.x + 10, target.y + target.height / 2, { button: "right" })
  await option(page, "复制相对路径").click()
  await expect(page.locator("body")).toHaveAttribute("data-copied", "第一份.md")
  await expect(first).toBeVisible()
})

test("originals use attachment preview and delete confirmation rather than regular file mutations", async ({
  page, history,
}) => {
  await desktop(page)
  const chat = history.save("原件", "完成")
  const base = "/sessions/" + chat.session_id
  const item = { id: crypto.randomUUID(), name: "角色原件.md", size: 4 }
  let deleted = false
  await page.route(base + "/uploads", route => route.fulfill({ json: deleted ? [] : [item] }))
  await page.route(base + "/uploads/" + item.id, route => {
    if (route.request().method() === "DELETE") {
      deleted = true
      return route.fulfill({ status: 204 })
    }
    return route.fulfill({ body: "test" })
  })
  const panel = await files(page, chat.session_id)
  await panel.getByRole("button", { name: "user_upload 上传原件" }).click({ button: "right" })
  await option(page, "打开").click()
  const file = panel.getByRole("button", { name: "预览 " + item.name })
  await file.click({ button: "right" })
  await expect(page.getByRole("menuitem")).toHaveText(["预览", "下载原件", "复制文件名", "复制到工作区", "删除原件"])
  await option(page, "预览").click()
  await expect(page.getByRole("dialog", { name: item.name })).toContainText("test")
  await page.keyboard.press("Escape")
  await blank(panel)
  await expect(page.getByRole("menuitem")).toHaveText(["上传文件", "刷新文件列表"])
  await page.keyboard.press("Escape")
  await file.click({ button: "right" })
  await option(page, "复制到工作区").click()
  const copy = page.getByRole("dialog", { name: "复制" })
  await expect(copy.getByLabel("目标路径")).toHaveValue(item.name)
  await copy.getByRole("button", { name: "取消" }).click()
  await file.click({ button: "right" })
  await option(page, "删除原件").click()
  await expect(panel.getByRole("button", { name: "确认删除" })).toBeVisible()
  expect(deleted).toBe(false)
  await panel.getByRole("button", { name: "确认删除" }).click()
  await expect(panel.getByText("暂无上传文件")).toBeVisible()
  expect(deleted).toBe(true)
})

test("regular browsers keep default context menus on file rows", async ({ page, history }) => {
  const chat = history.save("普通浏览器", "完成")
  await page.route("/sessions/" + chat.session_id + "/files?**", route => route.fulfill({ json: [entry("设定.md")] }))
  const panel = await files(page, chat.session_id)
  const file = panel.getByRole("button", { name: "设定.md" })
  const native = await file.evaluate(element =>
    element.dispatchEvent(new MouseEvent("contextmenu", { bubbles: true, cancelable: true })))
  expect(native).toBe(true)
  await expect(page.getByRole("menu")).toHaveCount(0)
})
