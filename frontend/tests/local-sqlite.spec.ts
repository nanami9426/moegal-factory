import { expect } from "@playwright/test"
import { liveTest } from "./live-fixture"

const test = liveTest("local_backend")

test("uses an isolated SQLite workspace with no cloud service or outbound connections", async ({
  page, live: { ui },
}) => {
  const cloudRequests: string[] = []
  page.on("request", request => {
    if (request.url().includes("/api/cloud/")) cloudRequests.push(request.url())
  })
  await page.goto(ui)
  await expect(page).toHaveURL(ui + "/")
  await page.getByRole("button", { name: "创建项目", exact: true }).click()
  const create = page.getByRole("dialog", { name: "创建项目" })
  await expect(create.getByLabel("云端沙箱")).toBeDisabled()
  await create.getByLabel("项目名称").fill("离线角色设计")
  await create.getByRole("button", { name: "创建", exact: true }).click()
  await expect(page).toHaveURL(/\/g\//)
  await page.getByRole("textbox", { name: "消息" }).fill("保存角色设定")
  await page.getByRole("button", { name: "发送消息", exact: true }).click()
  const checkReply = async (): Promise<void> => {
    const reply = page.locator(".assistant-message")
    const thinking = reply.getByRole("button", { name: "思考过程" })
    await expect(reply.locator(".thinking-toggle, .tool-activity, .markdown")).toHaveText([
      "思考过程", /write_file/, "思考过程", "已保存角色设定",
    ])
    await thinking.first().click()
    await expect(reply.locator(".thinking-text:visible")).toHaveText(["先整理角色设定。"])
    await thinking.last().click()
    await expect(reply.locator(".thinking-text:visible")).toHaveText(["先整理角色设定。", "核对写入结果。"])
    await thinking.first().click()
    await expect(reply.locator(".thinking-text:visible")).toHaveText(["核对写入结果。"])
  }
  await checkReply()
  await page.reload()
  await checkReply()
  await page.getByRole("button", { name: "查看项目文件" }).click()
  await page.getByRole("button", { name: "角色", exact: true }).click()
  await page.getByRole("button", { name: "主角.md" }).click()
  await expect(page.getByLabel("文件正文")).toHaveText("小夏是一名动画师。")
  expect(cloudRequests).toEqual([])
})
