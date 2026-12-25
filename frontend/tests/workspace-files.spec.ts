import { expect, type Page } from "@playwright/test"
import { test } from "./chat-fixture"

const MiB = 1024 ** 2
const readOnly = { read: true, download: true, rename: false, move: false, copy: false, delete: false, create: false }

function entry(path: string, size: number | null, role = "regular") {
  const directory = size === null
  return {
    name: path.split("/").at(-1), path, kind: directory ? "directory" : "file", role, size, version: "v1",
    modified_at: "2026-01-15T10:17:05Z", media_type: directory ? null : "application/octet-stream",
    permissions: role !== "regular" ? { ...readOnly, download: !directory } : {
      read: true, download: !directory, rename: true, move: true, copy: true, delete: true, create: directory,
    },
  }
}

async function openFiles(page: Page, id: string) {
  await page.goto("/c/" + id)
  await page.getByRole("button", { name: "查看本对话文件" }).click()
  return page.getByRole("dialog", { name: "本对话文件" })
}

test("resolves task outputs by environment and version from chat and task details", async ({ page, history }) => {
  const chat = history.save("导出结果", "见任务输出")
  const base = "/sessions/" + chat.session_id
  const model = entry("角色/成品/角色 #1.glb", 3 * 1024 ** 3)
  const image = entry("角色/成品/预览.png", 500)
  const report = entry("角色/成品/报告.txt", 14)
  const files = [model, image, report]
  chat.turns[0].tasks = [{
    id: crypto.randomUUID(), execution_environment: "windows", kind: "mcp.demo.copy", description: "生成模型",
    command: "", state: "completed", created: 1, queued: false, admitted: 2, started: 3, cancel_requested: false,
    result: {
      outputs: files.map(({ path, size, version }) => ({ path, size, version })),
      needs_review: true, warnings: ["请核对模型尺寸"], meshes: 3,
    },
  }]
  await page.route("**/tasks/*/logs?*", route => route.fulfill({ json: { entries: [], truncated: false } }))
  const queries: string[] = []
  let changed = false
  await page.route(base + "/file-info?**", route => {
    const params = new URL(route.request().url()).searchParams
    expect(params.get("execution_environment")).toBe("windows")
    const path = params.get("path")!
    queries.push(path)
    if (changed && path === model.path) return route.fulfill({ status: 404 })
    if (changed && path === report.path) return route.fulfill({ json: { ...report, version: "v2" } })
    return route.fulfill({ json: files.find(item => item.path === path) ?? entry(path, null) })
  })
  await page.route(base + "/files?**", route => {
    const path = new URL(route.request().url()).searchParams.get("path")
    return route.fulfill({ json: path === "角色/成品" ? files : [] })
  })
  const bodies: string[] = []
  await page.route(base + "/download?**", route => {
    const params = new URL(route.request().url()).searchParams
    bodies.push(params.get("path")!)
    expect(params.get("preview")).toBe("true")
    expect(params.get("version")).toBe("v1")
    expect(params.get("execution_environment")).toBe("windows")
    return route.fulfill({ body: "尺寸报告" })
  })
  await page.route(base + "/image?**", route => {
    const params = new URL(route.request().url()).searchParams
    bodies.push(params.get("path")!)
    expect(params.get("version")).toBe("v1")
    expect(params.get("execution_environment")).toBe("windows")
    return route.fulfill({ status: 413, json: { detail: "图片像素数过大。" } })
  })
  await page.goto("/c/" + chat.session_id)
  const thread = page.locator(".thread-content")
  const expand = thread.getByRole("button", { name: "3 个输出文件" })
  await expand.click()
  await expect(thread).toContainText("请切回本机 Windows")
  await expect(thread.getByRole("link", { name: /下载/ })).toHaveCount(0)
  expect(queries).toEqual([])
  await page.route("**/auth/execution-environment", route => route.fulfill({ json: {
    environment: "windows", windows_available: true, sandbox_available: true,
  } }))
  await page.reload()
  await expect(thread).toContainText("需要人工复核")
  expect(queries).toEqual([])
  await expand.click()
  const download = thread.getByRole("link", { name: "下载 角色 #1.glb" })
  await expect(download).toBeVisible()
  const url = new URL((await download.getAttribute("href"))!, page.url())
  expect(Object.fromEntries(url.searchParams)).toEqual({ path: model.path, version: "v1", execution_environment: "windows" })
  expect(bodies).toEqual([])
  await expect(thread.getByText("3.00 GiB")).toBeVisible()
  await thread.getByRole("button", { name: "预览 " + report.path }).click()
  await expect(page.getByRole("dialog", { name: report.name })).toContainText("尺寸报告")
  await page.keyboard.press("Escape")
  await thread.getByRole("button", { name: "定位 " + model.path }).click()
  const panel = page.getByRole("dialog", { name: "本对话文件" })
  await expect(panel.locator("[data-located]")).toContainText(model.name!)
  await panel.getByRole("button", { name: "上一级目录" }).click()
  await expect(panel.getByText("角色", { exact: true })).toBeVisible()
  await panel.getByRole("button", { name: "关闭本对话文件" }).click()
  await thread.getByRole("button", { name: /生成模型.*已完成/ }).click()
  const detail = page.getByRole("complementary", { name: "任务详情" })
  await expect(detail.getByLabel("任务结果")).toHaveText(JSON.stringify({ meshes: 3 }, null, 2))
  await expect(detail).toContainText("请核对模型尺寸")
  await detail.getByRole("button", { name: "预览 " + image.path }).click()
  await expect(page.getByRole("dialog", { name: image.name })).toContainText("图片像素数过大。")
  await page.keyboard.press("Escape")
  await detail.getByRole("button", { name: "定位 " + image.path }).click()
  await expect(panel.locator("[data-located]")).toContainText(image.name!)
  changed = true
  await panel.getByRole("button", { name: "关闭本对话文件" }).click()
  await expect(detail).toContainText("文件可能已移动或删除")
  await expect(detail).toContainText("文件已更改")
  await expect(download).toHaveCount(0)
  await expect(detail.getByRole("button", { name: "预览 " + report.path })).toHaveCount(0)
  expect([...new Set(bodies)]).toEqual([report.path, image.path])
  await page.getByRole("button", { name: "查看本对话文件" }).click()
  await expect(panel.getByText("对话根目录")).toBeVisible()
})

test("opens the original project for output files even when ordinary chat uses another environment", async ({ page, history }) => {
  await page.setViewportSize({ width: 360, height: 780 })
  const project = { id: crypto.randomUUID(), name: "建模", execution_environment: "windows" }
  const base = "/workspaces/" + project.id
  const chat = history.save("模型导出", "已完成")
  Object.assign(chat, { workspace_id: project.id })
  const file = entry("场景模型".repeat(12) + ".glb", 127)
  chat.turns[0].tasks = [{
    id: crypto.randomUUID(), execution_environment: "windows", kind: "test.process", description: "输出场景",
    command: "", state: "completed", created: 1, queued: false, admitted: 2, started: 3, cancel_requested: false,
    result: { outputs: [{ path: file.path, version: file.version, size: file.size, role: "model" }] },
  }]
  await page.route("/workspaces", route => route.fulfill({ json: [project] }))
  await page.route(base + "/file-info?**", route => route.fulfill({ json: file }))
  await page.route(base + "/files?**", route => route.fulfill({ json: [file] }))
  await page.route("**/tasks/*/logs?*", route => route.fulfill({ json: { entries: [], truncated: false } }))
  await page.goto("/g/" + project.id + "/c/" + chat.session_id)
  await page.getByRole("button", { name: /输出场景.*已完成/ }).click()
  const detail = page.getByRole("complementary", { name: "任务详情" })
  const link = detail.getByRole("link", { name: "下载 " + file.name })
  await expect(link).toBeInViewport({ ratio: 1 })
  expect(new URL((await link.getAttribute("href"))!, page.url()).pathname).toBe(base + "/download")
  await expect(detail.getByLabel("任务结果")).toHaveCount(0)
  expect(await detail.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
  await detail.getByRole("button", { name: "定位 " + file.path }).click()
  const panel = page.getByRole("dialog", { name: "项目文件" })
  await expect(panel.locator("[data-located]")).toContainText(file.name!)
})

test("mobile lists file details without loading binaries and uses bounded image and text previews", async ({
  page, history,
}) => {
  await page.setViewportSize({ width: 320, height: 700 })
  const chat = history.save("普通文件", "已保存")
  const base = "/sessions/" + chat.session_id
  await page.route(base + "/files?**", route => {
    const params = new URL(route.request().url()).searchParams
    expect(params.get("execution_environment")).toBe("sandbox")
    expect(params.get("details")).toBe("true")
    return route.fulfill({ json: [
      entry("角色 #1.glb", 3 * 1024 ** 3), entry("人物设定.docx", 33 * MiB), entry("角色.png", 500), entry("脚本.txt", 48 * MiB),
    ] })
  })
  const requests: string[] = []
  await page.route(base + "/download?**", route => {
    const params = new URL(route.request().url()).searchParams
    requests.push(params.get("path")!)
    expect(params.get("preview")).toBe("true")
    expect(params.get("execution_environment")).toBe("sandbox")
    expect(route.request().headers().range).toBe("bytes=0-1048575")
    return route.fulfill({ status: 206, body: "脚本开头" })
  })
  await page.route(base + "/image?**", route => {
    const params = new URL(route.request().url()).searchParams
    requests.push(params.get("path")!)
    expect(params.get("execution_environment")).toBe("sandbox")
    return route.fulfill({ status: 413, json: { detail: "图片像素数过大。" } })
  })
  const panel = await openFiles(page, chat.session_id)
  const file = panel.getByRole("button", { name: "角色 #1.glb" })
  await expect(file).toContainText("GLB · 3.00 GiB · 2026/01/")
  const download = panel.getByRole("link", { name: "下载 角色 #1.glb" })
  await expect(download).toBeInViewport({ ratio: 1 })
  const url = new URL((await download.getAttribute("href"))!, page.url())
  expect(url.searchParams.get("path")).toBe("角色 #1.glb")
  expect(url.searchParams.get("execution_environment")).toBe("sandbox")
  expect(url.searchParams.has("preview")).toBe(false)
  await file.click()
  await expect(page.getByRole("dialog", { name: "角色 #1.glb" }).getByRole("status")).toContainText("暂不支持")
  await page.keyboard.press("Escape")
  await panel.getByRole("button", { name: "人物设定.docx" }).click()
  await expect(page.getByRole("dialog", { name: "人物设定.docx" }).getByRole("status")).toContainText("32 MiB")
  await page.keyboard.press("Escape")
  expect(requests).toEqual([])
  await panel.getByRole("button", { name: "角色.png" }).click()
  await expect(page.getByRole("dialog", { name: "角色.png" }).getByRole("status")).toHaveText("图片像素数过大。")
  await page.keyboard.press("Escape")
  await panel.getByRole("button", { name: "脚本.txt" }).click()
  const preview = page.getByRole("dialog", { name: "脚本.txt" })
  await expect(preview.getByText("仅显示前 1 MiB 内容")).toBeVisible()
  await expect(preview.locator("pre")).toHaveText("脚本开头")
  // 开发环境 StrictMode 会挂载两次并取消旧请求，只核对实际读取过的路径。
  expect([...new Set(requests)]).toEqual(["角色.png", "脚本.txt"])
})

test("protects memory and applies individual project file permissions", async ({ page }) => {
  const project = { id: crypto.randomUUID(), name: "云端项目", execution_environment: "sandbox" }
  const base = "/workspaces/" + project.id
  await page.route("/workspaces", route => route.fulfill({ json: [project] }))
  await page.route(base + "/files?**", route => {
    const path = new URL(route.request().url()).searchParams.get("path")
    return route.fulfill({ json: path ? [entry("memory/MEMORY.md", 44, "memory")] : [
      { ...entry("锁定.bin", 45), permissions: { ...readOnly, download: false, copy: true } },
      entry("memory", null, "memory"), entry("user_upload", null, "upload"),
    ] })
  })
  await page.goto("/g/" + project.id)
  await page.getByRole("button", { name: "查看项目文件" }).click()
  const panel = page.getByRole("dialog", { name: "项目文件" })
  const uploads = panel.getByRole("button", { name: /user_upload/ })
  await expect(uploads).toHaveCount(1)
  await expect(uploads).toHaveAccessibleName("user_upload 上传原件")
  await expect(uploads.getByText("上传原件", { exact: true })).toBeVisible()
  await expect(uploads).not.toHaveAttribute("aria-expanded")
  const memory = panel.getByRole("button", { name: "memory 项目记忆", exact: true })
  await expect(memory.getByText("项目记忆", { exact: true })).toBeVisible()
  const entries = panel.getByRole("button", { name: /^(user_upload 上传原件|memory 项目记忆|锁定\.bin)$/ })
  await expect(entries).toHaveCount(3)
  await expect(entries.nth(0)).toHaveAccessibleName("user_upload 上传原件")
  await expect(entries.nth(1)).toHaveAccessibleName("memory 项目记忆")
  await expect(panel.getByRole("link")).toHaveCount(0)
  await panel.getByRole("button", { name: "更多操作" }).click()
  await expect(page.getByRole("menuitem")).toHaveText(["复制"])
  await page.keyboard.press("Escape")
  await memory.click()
  await expect(panel.getByText("memory", { exact: true })).toBeVisible()
  await expect(uploads).toHaveCount(0)
  await expect(panel.getByRole("button", { name: "MEMORY.md" })).toContainText("记忆 · 只读")
  await expect(panel.getByRole("link", { name: "下载 MEMORY.md" })).toHaveAttribute("href", base + "/download?path=memory%2FMEMORY.md")
  await expect(panel.getByRole("button", { name: /更多操作|添加文件|新建文件夹|上传文件/ })).toHaveCount(0)
  await panel.getByRole("button", { name: "上一级目录" }).click()
  await expect(memory).toBeVisible()
  await expect(panel.getByRole("button", { name: "锁定.bin" })).toBeVisible()
})

test("opens originals on drop and keeps the upload alive when navigating back", async ({ page }) => {
  const project = { id: crypto.randomUUID(), name: "原件项目", execution_environment: "windows" }
  const base = "/workspaces/" + project.id
  const model = { id: crypto.randomUUID(), name: "高模.glb", size: 4 }
  let finishUpload!: () => void
  const pending = new Promise<void>(resolve => { finishUpload = resolve })
  let uploaded = false
  let deleted = false
  await page.route("/workspaces", route => route.fulfill({ json: [project] }))
  await page.route(base + "/files?**", route => {
    expect(new URL(route.request().url()).searchParams.get("path")).toBe("")
    return route.fulfill({ json: [entry("角色", null)] })
  })
  await page.route(base + "/uploads", route => route.fulfill({ json: uploaded && !deleted ? [model] : [] }))
  await page.route(base + "/uploads?**", async route => {
    expect(route.request().method()).toBe("POST")
    const params = new URL(route.request().url()).searchParams
    expect(params.get("execution_environment")).toBe("windows")
    expect(params.get("name")).toBe(model.name)
    await pending
    uploaded = true
    return route.fulfill({ status: 201, json: model })
  })
  await page.route(base + "/uploads/" + model.id, route => {
    expect(route.request().method()).toBe("DELETE")
    deleted = true
    return route.fulfill({ status: 204 })
  })
  await page.goto("/g/" + project.id)
  await page.getByRole("button", { name: "查看项目文件" }).click()
  const panel = page.getByRole("dialog", { name: "项目文件" })
  const originals = panel.getByRole("button", { name: "user_upload 上传原件", exact: true })
  const regular = panel.getByRole("button", { name: "角色", exact: true })
  await expect(regular).toBeVisible()
  await expect(panel.getByRole("button", { name: "memory 项目记忆" })).toHaveCount(0)
  const files = await page.evaluateHandle(name => {
    const transfer = new DataTransfer()
    transfer.items.add(new File(["glTF"], name))
    return transfer
  }, model.name)
  await originals.dispatchEvent("drop", { dataTransfer: files })
  await expect(panel.getByText("user_upload", { exact: true })).toBeVisible()
  await expect(regular).toHaveCount(0)
  await expect(panel.getByRole("button", { name: /新建文件夹|添加文件/ })).toHaveCount(0)
  const transfer = panel.getByRole("button", { name: "移除 高模.glb" })
  try {
    await expect(transfer).toBeVisible()
    await panel.getByRole("button", { name: "上一级目录" }).click()
    await expect(regular).toBeVisible()
    await expect(transfer).toBeVisible()
  } finally {
    finishUpload()
  }
  await expect(transfer).toHaveCount(0)
  await originals.click()
  await expect(panel.getByRole("link", { name: "下载 高模.glb" })).toHaveAttribute("href", base + "/uploads/" + model.id)
  await panel.getByRole("button", { name: "删除 高模.glb" }).click()
  expect(deleted).toBe(false)
  await panel.getByRole("button", { name: "确认删除" }).click()
  await expect(panel.getByText("暂无上传文件")).toBeVisible()
  expect(deleted).toBe(true)
  await panel.getByRole("button", { name: "上一级目录" }).click()
  await expect(panel.getByText("项目根目录")).toBeVisible()
  await expect(originals).toBeVisible()
  await expect(regular).toBeVisible()
})

test("submits the selected source version, rejects protected paths and surfaces a conflict", async ({
  page, history,
}) => {
  await page.setViewportSize({ width: 320, height: 700 })
  const chat = history.save("复制工作目录", "已保存")
  const base = "/sessions/" + chat.session_id
  const operations: unknown[] = []
  await page.route(base + "/files?**", route => route.fulfill({ json: [entry("模型", null)] }))
  await page.route(base + "/file-operations?**", route => {
    const params = new URL(route.request().url()).searchParams
    expect(params.get("execution_environment")).toBe("sandbox")
    operations.push(route.request().postDataJSON())
    return route.fulfill({ status: 409, json: { detail: "文件或目录已变化，请刷新后重试。" } })
  })
  const panel = await openFiles(page, chat.session_id)
  await panel.getByRole("button", { name: "更多操作" }).click()
  await page.getByRole("menuitem", { name: "复制" }).click()
  const dialog = page.getByRole("dialog", { name: "复制" })
  const submit = dialog.getByRole("button", { name: "确认复制" })
  await expect(submit).toBeInViewport({ ratio: 1 })
  for (const path of ["memory/MEMORY.md", "USER_UPLOAD/模型", "../模型", "模型/子目录"]) {
    await dialog.getByLabel("目标路径").fill(path)
    await submit.click()
    await expect(dialog.getByRole("alert")).toBeVisible()
  }
  expect(operations).toEqual([])
  await dialog.getByLabel("目标路径").fill("模型副本")
  await submit.click()
  await expect(dialog.getByRole("alert")).toContainText("请刷新后重试")
  expect(operations).toEqual([{ action: "copy", path: "模型", expected_version: "v1", destination: "模型副本" }])
  await expect(dialog.getByLabel("目标路径")).toHaveValue("模型副本")
})

test("previews originals by ID and requests only the start of a large text file", async ({ page, history }) => {
  const chat = history.save("查看原件", "收到")
  const base = "/sessions/" + chat.session_id + "/uploads"
  const text = { id: crypto.randomUUID(), name: "日志.md", size: 77 * MiB }
  const image = { id: crypto.randomUUID(), name: "图片.webp", size: 288, media_type: "image/webp" }
  await page.route(base, route => route.fulfill({ json: [text, image] }))
  await page.route(base + "/" + text.id, route => {
    expect(route.request().headers().range).toBe("bytes=0-1048575")
    // 即使原件服务忽略 Range，也不能将后半部分显示出来。
    return route.fulfill({ body: "a".repeat(MiB) + "结尾" })
  })
  await page.route(base + "/" + image.id + "/preview?full=true", route => route.fulfill({
    contentType: "image/png", body: Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aZFcAAAAASUVORK5CYII=", "base64"),
  }))
  const panel = await openFiles(page, chat.session_id)
  await panel.getByRole("button", { name: "user_upload 上传原件", exact: true }).click()
  await panel.getByRole("button", { name: "预览 日志.md" }).click()
  const preview = page.getByRole("dialog", { name: text.name })
  await expect(preview.getByText("仅显示前 1 MiB 内容")).toBeVisible()
  expect(await preview.locator("pre").evaluate(node => node.textContent?.length)).toBe(MiB)
  await page.keyboard.press("Escape")
  await panel.getByRole("button", { name: "预览 图片.webp" }).click()
  await expect(page.getByRole("img", { name: image.name })).toHaveJSProperty("naturalWidth", 1)
})
