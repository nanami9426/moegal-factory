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
      entry("memory", null, "memory"), entry("user_upload", null, "upload"),
      { ...entry("锁定.bin", 45), permissions: { ...readOnly, download: false, copy: true } },
    ] })
  })
  await page.goto("/g/" + project.id)
  await page.getByRole("button", { name: "查看项目文件" }).click()
  const panel = page.getByRole("dialog", { name: "项目文件" })
  const uploads = panel.getByRole("button", { name: /user_upload/ })
  await expect(uploads).toHaveCount(1)
  await expect(uploads).toHaveAccessibleName("user_upload 上传原件")
  await expect(uploads.getByText("上传原件", { exact: true })).toBeVisible()
  await expect(uploads).toHaveAttribute("aria-expanded", "false")
  await expect(panel.getByRole("link")).toHaveCount(0)
  await panel.getByRole("button", { name: "更多操作" }).click()
  await expect(page.getByRole("menuitem")).toHaveText(["复制"])
  await page.keyboard.press("Escape")
  await panel.getByRole("button", { name: "memory", exact: true }).click()
  await expect(panel.getByRole("button", { name: "MEMORY.md" })).toContainText("记忆 · 只读")
  await expect(panel.getByRole("link", { name: "下载 MEMORY.md" })).toHaveAttribute("href", base + "/download?path=memory%2FMEMORY.md")
  await expect(panel.getByRole("button", { name: /更多操作|添加文件|新建文件夹/ })).toHaveCount(0)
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
  await panel.getByRole("button", { name: "预览 日志.md" }).click()
  const preview = page.getByRole("dialog", { name: text.name })
  await expect(preview.getByText("仅显示前 1 MiB 内容")).toBeVisible()
  expect(await preview.locator("pre").evaluate(node => node.textContent?.length)).toBe(MiB)
  await page.keyboard.press("Escape")
  await panel.getByRole("button", { name: "预览 图片.webp" }).click()
  await expect(page.getByRole("img", { name: image.name })).toHaveJSProperty("naturalWidth", 1)
})
