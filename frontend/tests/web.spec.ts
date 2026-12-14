import { expect } from "@playwright/test"
import { test } from "./chat-fixture"
import type { WebCard } from "../src/chat/session"

const url = "https://docs.python.org/3/library/asyncio-task.html"
const search: WebCard = {
  id: "search", kind: "search", queries: ["Python TaskGroup", "异步任务"], status: "running",
  sources: [], warnings: [], error: null, characters: 0, truncated: false,
}

test("keeps live web cards in order and restores the sources and citation after reload", async ({ page, history }) => {
  const session = history.save("搜索并阅读文档", "")
  const turn = session.turns[0]
  turn.status = "streaming"
  turn.activity = [{ kind: "web", id: "search", preamble: "先查官方文档。" }]
  turn.web_cards = [{ ...search }]
  let finish!: () => void
  const completed = new Promise<void>(resolve => { finish = resolve })
  await page.route("**/sessions/*/events", async route => {
    await completed
    await route.fulfill({ contentType: "text/event-stream",
      body: "data: " + JSON.stringify({ type: "snapshot", session }) + "\n\n" })
  })
  await page.goto("/c/" + session.session_id)
  const rows = page.getByRole("list", { name: "工具调用记录" }).locator("details")
  await rows.first().getByText("搜索中").click()
  await expect(rows.first().getByRole("list", { name: "搜索词" }).locator("li")).toHaveText(search.queries)
  const sources = [{ url, title: "Coroutines and Tasks", snippet: "创建并等待一组异步任务。" }]
  Object.assign(turn.web_cards[0], { status: "completed", sources })
  turn.executions = [{ id: "cmd", command: "python -V", status: "completed", stdout: "3.11",
    stderr: "", exit_code: 0, truncated: false }]
  turn.activity.push({ kind: "command", id: "cmd", preamble: "确认版本。" },
    { kind: "web", id: "fetch", preamble: "核对原文。" })
  turn.web_cards.push({ ...search, id: "fetch", kind: "fetch", queries: [], status: "completed",
    sources: [{ ...sources[0], snippet: "" }], characters: 30000, truncated: true })
  turn.status = "completed"
  turn.assistant = "详见 [官方文档](" + url + ")。"
  finish()
  await expect(rows.first().getByText(sources[0].snippet)).toBeVisible()
  await expect(page.locator(".assistant-message").locator(".markdown, .command-preview")).toHaveText([
    "先查官方文档。", "搜索网页", "确认版本。", "执行终端命令", "核对原文。", "阅读网页", "详见 官方文档。",
  ])
  for (const width of [1280, 375]) {
    await page.setViewportSize({ width, height: 800 })
    await page.reload()
    await expect(rows.locator(".command-status")).toHaveText(["找到 1 个来源", "已完成", "已截断"])
    await rows.first().locator("summary").press("Enter")
    const source = rows.first().getByRole("link")
    await expect(source).toHaveAttribute("href", url)
    await expect(source).toHaveAttribute("rel", "noopener noreferrer")
    await expect(source).toHaveAttribute("target", "_blank")
    await rows.last().locator("summary").click()
    await expect(rows.last().getByText("已读取 30,000 个字符，正文已截断")).toBeVisible()
    expect(await rows.first().evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
    // Streamdown 先展示目标地址，确认后才会访问外部网站。
    await page.getByRole("button", { name: "官方文档" }).click()
    await expect(page.getByText(url, { exact: true })).toBeVisible()
    await page.keyboard.press("Escape")
  }
})

test("distinguishes empty, interrupted and failed searches and rejects unsafe source links", async ({ page, history }) => {
  const session = history.save("核查资料", "资料不足。")
  const turn = session.turns[0]
  turn.web_cards = [
    { ...search, id: "empty", status: "completed" },
    { ...search, id: "cancel", status: "interrupted" },
    { ...search, id: "fail", status: "failed", error: "联网请求超时" },
    { ...search, id: "partial", status: "completed", warnings: ["搜索词 1：连接失败"],
      sources: [{ url: "javascript:alert(1)", title: "<script>test</script>", snippet: "摘要" }] },
  ]
  turn.activity = turn.web_cards.map(card => ({ kind: "web", id: card.id, preamble: "" }))
  await page.goto("/c/" + session.session_id)
  const rows = page.locator(".web-activity")
  await expect(rows.locator(".command-status")).toHaveText(["未找到结果", "已中断", "搜索失败", "部分失败 · 1 个来源"])
  await rows.nth(2).locator("summary").click()
  await expect(rows.nth(2).getByText("联网请求超时")).toBeVisible()
  await rows.last().locator("summary").click()
  await expect(rows.last().getByText("搜索词 1：连接失败")).toBeVisible()
  await expect(rows.last().getByText("<script>test</script>")).toBeVisible()
  await expect(rows.locator("a, script")).toHaveCount(0)
})
