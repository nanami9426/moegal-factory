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
  await expect(page).toHaveURL(ui + "/local")
  await page.getByRole("button", { name: "创建项目", exact: true }).click()
  const create = page.getByRole("dialog", { name: "创建项目" })
  await expect(create.getByLabel("云端沙箱")).toBeDisabled()
  await create.getByLabel("项目名称").fill("离线角色设计")
  await create.getByRole("button", { name: "创建", exact: true }).click()
  await expect(page).toHaveURL(/\/local\/g\//)
  await page.getByRole("textbox", { name: "消息" }).fill("保存角色设定")
  await page.getByRole("button", { name: "发送消息", exact: true }).click()
  await expect(page.locator(".markdown")).toHaveText("已保存角色设定")
  await page.reload()
  await expect(page.locator(".markdown")).toHaveText("已保存角色设定")
  await page.getByRole("button", { name: "查看项目文件" }).click()
  await page.getByRole("button", { name: "角色", exact: true }).click()
  await page.getByRole("button", { name: "主角.md" }).click()
  await expect(page.getByLabel("文件正文")).toHaveText("小夏是一名动画师。")
  expect(cloudRequests).toEqual([])
})
