import { expect, type Locator, type Page } from "@playwright/test"
import { flash, test } from "./chat-fixture"

const local = "45385540-0b89-4669-bfb4-a2a687ec59f0"
const cloud = "6b87b9cb-2556-4ade-a32a-cb9ca17fb071"
const project = "3355e799-1ff2-49d7-9c7d-22526e8475c0"
const file = (name: string, directory = false) => ({
  name, kind: directory ? "directory" : "file", role: "regular", version: "v1", size: directory ? null : 42,
  permissions: { read: true, download: !directory, rename: true, move: true, copy: true, delete: true, create: directory },
})

async function setup(page: Page, paired = true, source = "local") {
  await page.addInitScript(({ paired, source }) => {
    Object.defineProperty(window, "isTauri", { value: true })
    window.__MOEGAL_NATIVE_FILES__ = paired
    localStorage.setItem("moegal.default-source", source)
    let finish: (() => void) | undefined
    Object.defineProperty(window, "__TAURI_INTERNALS__", { value: {
      transformCallback: () => 1, unregisterCallback: () => {},
      async invoke(cmd: string, params: { target?: object; action?: string; id: string; progress?: { onmessage: Function } }) {
        const { target, action, id, progress } = params
        sessionStorage.setItem("native-test", JSON.stringify({ cmd, target, action, id }))
        if (cmd === "cancel_native_save") { finish?.(); return }
        if (action === "save" && sessionStorage.getItem("hold-save")) {
          progress?.onmessage({ written: 12, total: 42 })
          await new Promise<void>(resolve => { finish = resolve })
          throw "已取消保存。"
        }
        if (action === "save" || action === "save_open") return { message: "已保存", saved: "last-id" }
        return { message: "操作成功" }
      },
    } })
  }, { paired, source })
  await page.route("**/auth/runtime", route => route.fulfill({ json: { mode: "local", cloud_configured: true } }))
  await page.route("**/api/local/auth/local-session", route => route.fulfill({ json: { id: local, username: "本机" } }))
  await page.route("**/api/cloud/auth/me", route => route.fulfill({ json: { id: cloud, username: "云端" } }))
  await page.route("**/api/*/models", route => route.fulfill({ json: { default_model: flash.id, models: [flash] } }))
  await page.route("**/api/*/sessions", route => route.fulfill({ json: { sessions: [] } }))
  for (const origin of ["local", "cloud"]) {
    const data = origin === "local" ? { name: "本机素材", execution_environment: "windows" }
      : { name: "云端素材", execution_environment: "sandbox" }
    const base = "**/api/" + origin + "/workspaces"
    await page.route(base, route => route.fulfill({ json: [{ id: project, ...data }] }))
    await page.route(base + "/" + project + "/files?**", route => {
      const directory = new URL(route.request().url()).searchParams.get("path")
      return route.fulfill({ json: directory ? [file("预览 #1.png")] : [
        file("场景", true), file("角色 #1.blend"), file("危险.txt.exe"), file("工具.ps1"), file("引用.lnk"),
      ] })
    })
  }
}

async function call(page: Page) {
  return page.evaluate(() => JSON.parse(sessionStorage.getItem("native-test") || "{}"))
}

async function choose(row: Locator, action: string) {
  await row.click({ button: "right" })
  await row.page().getByRole("menuitem", { name: action, exact: true }).click()
}

async function open(page: Page, name = "本机素材") {
  await page.goto("/")
  await choose(page.getByRole("button", { name, exact: true }), "查看项目文件")
  const panel = page.getByRole("dialog", { name: "项目文件" })
  await expect(panel).toContainText("角色 #1.blend")
  return panel
}

test("native actions are scoped to the clicked project, current directory and versioned file", async ({ page }) => {
  await setup(page, true, "cloud")
  await page.goto("/")
  await choose(page.getByRole("button", { name: "本机素材", exact: true }), "复制项目路径")
  await expect.poll(() => call(page)).toMatchObject({
    action: "copy_path", target: { source: "local", owner: local, file: { collection: "workspaces", kind: "directory", id: project, path: "" } },
  })
  const panel = await open(page)
  const model = panel.getByRole("button", { name: "角色 #1.blend", exact: true })
  await choose(model, "使用默认程序打开")
  const target = { source: "local", owner: local, file: {
    collection: "workspaces", kind: "file", id: project, version: "v1", path: "角色 #1.blend",
  } }
  expect((await call(page)).target).toEqual(target)
  await choose(model, "在资源管理器中显示")
  expect(await call(page)).toMatchObject({ action: "reveal", target })
  await panel.getByRole("button", { name: "场景", exact: true }).click()
  await panel.getByRole("button", { name: "在资源管理器中打开" }).click()
  expect(await call(page)).toMatchObject({ action: "open", target: { file: { kind: "directory", path: "场景" } } })
  await choose(panel.getByRole("button", { name: "预览 #1.png", exact: true }), "复制图片")
  expect(await call(page)).toMatchObject({ action: "copy_image", target: { file: { path: "场景/预览 #1.png" } } })
})

test("dangerous types and unpaired workbenches never offer direct open", async ({ page }) => {
  await setup(page)
  const panel = await open(page)
  for (const name of ["危险.txt.exe", "工具.ps1", "引用.lnk"]) {
    await panel.getByRole("button", { name, exact: true }).click({ button: "right" })
    await expect(page.getByRole("menuitem", { name: "使用默认程序打开" })).toHaveCount(0)
    await expect(page.getByRole("menuitem", { name: "另存为…" })).toBeVisible()
    await page.keyboard.press("Escape")
  }
  await page.evaluate(() => { window.__MOEGAL_NATIVE_FILES__ = false })
  await panel.getByRole("button", { name: "刷新文件" }).click()
  await expect(panel.getByRole("button", { name: "在资源管理器中打开" })).toHaveCount(0)
  await panel.getByRole("button", { name: "角色 #1.blend", exact: true }).click({ button: "right" })
  await expect(page.getByRole("menuitem", { name: /绝对路径|资源管理器|另存为|默认程序/ })).toHaveCount(0)
  await expect(page.getByRole("menuitem", { name: "下载", exact: true })).toBeVisible()
})

test("cloud save/open cannot expose local commands, and the resulting opaque ID locates only the saved file", async ({ page }) => {
  await setup(page)
  const panel = await open(page, "云端素材")
  await expect(panel.getByRole("button", { name: "在资源管理器中打开" })).toHaveCount(0)
  const row = panel.getByRole("button", { name: "角色 #1.blend", exact: true })
  await row.click({ button: "right" })
  await expect(page.getByRole("menuitem", { name: /绝对路径|资源管理器|默认程序/ })).toHaveCount(0)
  await page.getByRole("menuitem", { name: "保存到本机并打开…" }).click()
  expect(await call(page)).toMatchObject({
    action: "save_open", target: { source: "cloud", owner: cloud, file: { id: project, path: "角色 #1.blend", version: "v1" } },
  })
  await page.getByRole("button", { name: "打开所在目录" }).click()
  expect(await call(page)).toEqual({ cmd: "reveal_saved", id: "last-id" })
})

test("cancel save uses the same ID even inside a file dialog", async ({ page }) => {
  await setup(page)
  const panel = await open(page)
  await page.evaluate(() => sessionStorage.setItem("hold-save", "1"))
  await choose(panel.getByRole("button", { name: "角色 #1.blend", exact: true }), "另存为…")
  const { id } = await call(page)
  await expect(page.getByRole("progressbar", { name: "保存进度" })).toHaveJSProperty("value", 12)
  await page.getByRole("button", { name: "取消保存" }).click()
  expect(await call(page)).toEqual({ cmd: "cancel_native_save", id })
  await expect(page.getByText("已取消保存。")).toBeVisible()
})

test("ordinary directory drop and upload originals are separate destinations, folders are rejected", async ({ page }) => {
  await setup(page)
  const panel = await open(page)
  const uploads: string[] = []
  await page.route("**/workspaces/" + project + "/files?**", route => {
    if (route.request().method() !== "POST") return route.fallback()
    uploads.push(new URL(route.request().url()).searchParams.get("path")!)
    return route.fulfill({ status: 201 })
  })
  await panel.getByRole("button", { name: "场景", exact: true }).click()
  await expect(panel.getByRole("button", { name: "预览 #1.png" })).toBeVisible()
  const drop = panel.locator(".file-body")
  const files = await page.evaluateHandle(() => {
    const data = new DataTransfer()
    data.items.add(new File(["a"], "素材 #1.txt"))
    data.items.add(new File(["b"], "素材 #2.txt"))
    return data
  })
  await drop.dispatchEvent("dragover", { dataTransfer: files })
  await expect(panel).toContainText("松开以添加到当前目录 · 本机")
  await drop.dispatchEvent("drop", { dataTransfer: files })
  await expect.poll(() => uploads.sort()).toEqual(["场景/素材 #1.txt", "场景/素材 #2.txt"])
  await page.evaluate(() => Object.defineProperty(DataTransferItem.prototype, "webkitGetAsEntry",
    { value: () => ({ isDirectory: true }) }))
  await drop.dispatchEvent("drop", { dataTransfer: files })
  await expect(panel).toContainText("暂不支持拖入文件夹")
  expect(uploads.length).toBe(2)
})

test("previous backend without pairing retains browser functions and hides all native file commands", async ({ page }) => {
  await setup(page, false)
  const panel = await open(page)
  await panel.getByRole("button", { name: "角色 #1.blend", exact: true }).click({ button: "right" })
  await expect(page.getByRole("menuitem", { name: /资源管理器|另存为|默认程序|复制绝对路径/ })).toHaveCount(0)
  await expect(page.getByRole("menuitem", { name: "预览" })).toBeVisible()
  await expect(page.getByRole("menuitem", { name: "下载" })).toBeVisible()
  expect(await call(page)).toEqual({})
})

test("attachment commands use an upload ID, never the display name or workspace path", async ({ page }) => {
  await setup(page)
  const id = crypto.randomUUID()
  const original = { id: crypto.randomUUID(), name: "主角.png", size: 56, media_type: "image/png" }
  const detail = {
    session_id: id, updated_at: new Date().toISOString(), title_pending: false, title: "看看图片",
    turns: [{ id: crypto.randomUUID(), user: "看看图片", assistant: "收到", model: flash, attachments: [original] }],
  }
  await page.route("**/api/local/sessions", route => route.fulfill({ json: { sessions: [detail] } }))
  await page.route("**/api/local/sessions/" + id, route => route.fulfill({ json: detail }))
  const pixel = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aZFcAAAAASUVORK5CYII=", "base64")
  await page.route("**/uploads/" + original.id + "**", route => route.fulfill({ contentType: "image/png", body: pixel }))
  await page.goto("/")
  await page.getByRole("link", { name: "看看图片", exact: true }).click()
  const row = page.locator(".message-attachment")
  await row.click({ button: "right" })
  await expect(page.getByRole("menuitem", { name: "使用默认程序打开" })).toHaveCount(0)
  await page.getByRole("menuitem", { name: "复制图片" }).click()
  expect((await call(page)).target.file).toEqual({ collection: "sessions", id, kind: "upload", upload_id: original.id })
  await choose(row, "在资源管理器中显示")
  expect(await call(page)).toMatchObject({ action: "reveal", target: { source: "local", owner: local } })
  await choose(row, "查看原图")
  const viewer = page.getByRole("dialog", { name: "主角.png" })
  await choose(viewer.getByRole("img"), "复制图片")
  expect(await call(page)).toMatchObject({ action: "copy_image", target: { file: { kind: "upload", upload_id: original.id } } })
  await expect(viewer).toBeVisible()
  await page.keyboard.press("Escape")
  await expect(viewer).toHaveCount(0)
  await page.route("**/workspaces/" + project + "/uploads", route => route.fulfill({ json: [original] }))
  await choose(page.getByRole("button", { name: "本机素材", exact: true }), "查看项目文件")
  const panel = page.getByRole("dialog", { name: "项目文件" })
  await panel.getByRole("button", { name: /user_upload/ }).click()
  await choose(panel.locator(".upload-manager li"), "另存为…")
  expect((await call(page)).target.file).toEqual({ collection: "workspaces", id: project, kind: "upload", upload_id: original.id })
})

test("task result actions pin the recorded version and disappear for a changed file", async ({ page }) => {
  await setup(page)
  const id = crypto.randomUUID()
  const entry = { ...file("成品.glb"), path: "角色/成品.glb" }
  const changed = { ...file("旧图.png"), path: "旧图.png" }
  const detail = {
    session_id: id, updated_at: new Date().toISOString(), title_pending: false, title: "任务导出",
    turns: [{ id: crypto.randomUUID(), user: "任务导出", assistant: "完成", model: flash, tasks: [{
      id: crypto.randomUUID(), kind: "mcp.demo.copy", description: "模型导出", execution_environment: "windows",
      command: "", state: "completed", created: 1, admitted: 2, started: 3, queued: false, cancel_requested: false,
      result: { outputs: [entry, changed] },
    }] }],
  }
  await page.route("**/api/local/sessions", route => route.fulfill({ json: { sessions: [detail] } }))
  await page.route("**/api/local/sessions/" + id, route => route.fulfill({ json: detail }))
  await page.route("**/file-info?**", route => {
    const path = new URL(route.request().url()).searchParams.get("path")
    return route.fulfill({ json: path === entry.path ? entry : { ...changed, version: "v2" } })
  })
  await page.goto("/")
  await page.getByRole("link", { name: "任务导出", exact: true }).click()
  await page.getByRole("button", { name: "2 个输出文件" }).click()
  await expect(page.getByText(/文件已更改/)).toBeVisible()
  const outputs = page.getByRole("list", { name: "输出文件" }).getByRole("listitem")
  await choose(outputs.filter({ hasText: entry.path }), "使用默认程序打开")
  expect((await call(page)).target.file).toEqual({ collection: "sessions", id, kind: "file", path: entry.path, version: "v1" })
  await outputs.filter({ hasText: changed.path }).click({ button: "right" })
  await expect(page.getByRole("menuitem", { name: /另存为|默认程序|复制图片|下载/ })).toHaveCount(0)
})

test("a folder cannot become an empty chat upload", async ({ page }) => {
  await setup(page)
  await page.goto("/")
  const form = page.getByRole("form", { name: "发送聊天消息" })
  let submitted = false
  await page.route("**/uploads/drafts?**", route => { submitted = true; return route.abort() })
  const files = await page.evaluateHandle(() => {
    Object.defineProperty(DataTransferItem.prototype, "webkitGetAsEntry", { value: () => ({ isDirectory: true }) })
    const transfer = new DataTransfer()
    transfer.items.add(new File([], "设计目录"))
    return transfer
  })
  await form.dispatchEvent("dragover", { dataTransfer: files })
  await expect(form).toContainText("松开以添加到当前对话 · 本机")
  await form.dispatchEvent("drop", { dataTransfer: files })
  await expect(form).toContainText("暂不支持拖入文件夹")
  expect(submitted).toBe(false)
})
