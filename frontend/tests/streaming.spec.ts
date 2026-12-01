import { spawn } from "node:child_process"
import { once } from "node:events"
import { createInterface } from "node:readline"
import { fileURLToPath } from "node:url"
import { expect, test } from "@playwright/test"

test("resumes the same reply before acknowledgement, before the first word, and after a fragment", async ({ page, baseURL, request }) => {
  const child = spawn("uv", ["run", "--locked", "python", "-u", "-m", "frontend.tests.streaming_backend"], {
    cwd: fileURLToPath(new URL("../../", import.meta.url)), stdio: ["pipe", "pipe", "inherit"],
    env: { ...process.env, PYDANTIC_AI_NO_BANNER: "1" },
  })
  const exited = once(child, "exit")
  const lines = createInterface({ input: child.stdout })
  let releaseReceipt!: () => void
  const holdReceipt = new Promise<void>(resolve => { releaseReceipt = resolve })
  try {
    const api = await Promise.race([
      once(lines, "line").then(([line]) => String(line)),
      exited.then(([code]) => { throw new Error("Test API exited during startup: " + code) }),
    ])
    const puts: string[] = []
    let accepted = false
    // Serve the Vite UI on the test API's origin. EventSource and SQLite both use the real backend.
    await page.route(api + "/**", async route => {
      const url = new URL(route.request().url())
      if (route.request().method() === "PUT") {
        puts.push(url.pathname)
        if (puts.length === 1) {
          const response = await route.fetch()
          accepted = response.status() === 202
          await holdReceipt
          await route.fulfill({ response })
          return
        }
      }
      if (/^\/(models|sessions)(\/|$)/.test(url.pathname)) return route.continue()
      const asset = await route.fetch({ url: new URL(url.pathname + url.search, baseURL).href })
      await route.fulfill({ response: asset })
    })

    await page.goto(api)
    const prompt = "帮我写一个发生在海边的夏日故事，开头请描写车站和晚风。"
    const fallback = Array.from(prompt).slice(0, 24).join("") + "…"
    const input = page.getByRole("textbox", { name: "消息" })
    await input.fill(prompt)
    await page.getByRole("button", { name: "发送消息" }).click()
    const row = page.getByRole("button", { name: fallback })
    await expect(row).toHaveAttribute("aria-current", "page")
    await expect.poll(() => accepted).toBe(true)
    await page.reload({ waitUntil: "domcontentloaded" })
    await expect.poll(() => puts.length).toBeGreaterThan(1)
    releaseReceipt()
    await expect(row).toHaveAttribute("aria-current", "page")
    await expect(page.getByText("正在回复")).toBeVisible()
    await expect.poll(() => page.evaluate(() => Object.keys(JSON.parse(sessionStorage.getItem("moegal.chat.v2")!).outbox))).toEqual([])

    await page.reload({ waitUntil: "domcontentloaded" })
    await expect(page.locator(".turn")).toHaveCount(1)
    await expect(page.getByText("正在回复")).toBeVisible()
    await request.post(api + "/_test/release/first")
    await expect(page.locator(".markdown")).toHaveText("第一段")
    await page.reload({ waitUntil: "domcontentloaded" })
    await expect(page.locator(".markdown")).toHaveText("第一段")
    await page.getByRole("button", { name: "新对话" }).click()
    await input.fill("另一段对话的草稿")
    await row.click()
    await expect(page.locator(".markdown")).toHaveText("第一段")
    await request.post(api + "/_test/release/last")
    await expect(page.locator(".markdown")).toHaveText("第一段，第二段。")
    await input.fill("继续写下去")
    // Hold history polling to verify that title delivery works through the open event stream.
    await page.route(api + "/sessions", route => route.fulfill({ status: 503 }))
    const title = await request.post(api + "/_test/release/title")
    expect((await title.json()).calls).toBe(1)
    await expect(page.getByRole("button", { name: "海边的夏天" })).toHaveAttribute("aria-current", "page")
    await expect(page.locator(".thread-title")).toHaveText("海边的夏天")
    await expect(input).toHaveValue("继续写下去")
    await expect(page.locator(".turn")).toHaveCount(1)
    expect(new Set(puts).size).toBe(1)
    await page.getByRole("button", { name: "新对话" }).click()
    await expect(input).toHaveValue("另一段对话的草稿")
  } finally {
    releaseReceipt()
    await page.close()
    child.stdin.end()
    await exited
    lines.close()
  }
})
