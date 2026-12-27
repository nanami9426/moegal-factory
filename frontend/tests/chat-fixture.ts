import { expect, test as base, type Page, type Route } from "@playwright/test"
import type { SessionSummary, Turn } from "../src/chat/session"
import type { ModelOption } from "../src/models/use-model-catalog"

export const sessionId = "362b3f62-52cd-4716-a76d-b1c8185f17ea"
export const flash: ModelOption = { id: "test-vision", name: "Vision Model", supports_images: true }
export const pro: ModelOption = { id: "test-text", name: "Text Model", supports_images: false }
const catalog = { default_model: flash.id, models: [flash, pro] }
export const turnRoute = "**/sessions/*/turns/*"

export function sessionFrom(route: Route) {
  return new URL(route.request().url()).pathname.split("/")[2]
}

class History {
  sessions = new Map<string, SessionSummary & { turns: Turn[] }>()
  save(user: string, assistant: string, model = flash, id: string = this.sessions.size ? crypto.randomUUID() : sessionId,
       turnId: string = crypto.randomUUID()) {
    const session = this.sessions.get(id) ?? {
      session_id: id, title: user, title_pending: false, updated_at: "", turns: [],
    }
    if (!session.turns.some(turn => turn.id === turnId)) {
      const previous = session.turns.filter(turn => !turn.task_update && (!turn.status || turn.status === "completed")).at(-1)?.model
      session.turns.push({ id: turnId, user, assistant, model, switched_from: previous && previous.id !== model.id ? previous : null })
    }
    session.updated_at = new Date().toISOString()
    this.sessions.set(id, session)
    return session
  }
  reply(route: Route, answer: string) {
    const body = route.request().postDataJSON()
    const tid = new URL(route.request().url()).pathname.split("/").pop()!
    const session = this.save(body.message, answer, body.model === pro.id ? pro : flash, sessionFrom(route), tid)
    if (body.create_session) Object.assign(session, { workspace_id: body.workspace_id ?? null })
    return route.fulfill({ status: 202, json: session })
  }
}

export const test = base.extend<{ history: History }>({
  history: [async ({ context }, use) => {
    await context.route("**/auth/runtime", route => route.fulfill({ json: { mode: "legacy", cloud_configured: false } }))
    await context.route("**/auth/me", route => route.fulfill({ json: { id: "tester", username: "Tester" } }))
    await context.route("**/auth/execution-environment", route => route.fulfill({ json: {
      environment: "sandbox", windows_available: false, sandbox_available: true,
    } }))
    await context.route("**/workspaces", route => route.fulfill({ json: [] }))
    await context.route("**/sessions/*/files?**", route => route.fulfill({ json: [] }))
    await context.route("**/sessions/*/uploads", route => route.fulfill({ json: [] }))
    const history = new History()
    await context.route(turnRoute, route => route.abort())
    await context.route("/models", route => route.fulfill({ json: catalog }))
    await context.route("**/sessions", route => {
      const sessions = [...history.sessions.values()].sort((a, b) => b.updated_at.localeCompare(a.updated_at))
      return route.fulfill({ json: { sessions: sessions.map(({ turns, ...summary }) => summary) } })
    })
    await context.route("**/sessions/*", route => {
      const id = sessionFrom(route)
      if (route.request().method() === "DELETE") {
        history.sessions.delete(id)
        return route.fulfill({ status: 204 })
      }
      const session = history.sessions.get(id)
      if (session && route.request().method() === "PATCH") {
        session.title = route.request().postDataJSON().title
        session.title_pending = false
        const { turns, ...summary } = session
        return route.fulfill({ json: summary })
      }
      return session ? route.fulfill({ json: session })
        : route.fulfill({ status: 404, json: { detail: "会话不存在" } })
    })
    await context.route("**/sessions/*/events", route => {
      const session = history.sessions.get(sessionFrom(route))
      return route.fulfill({ contentType: "text/event-stream",
        body: "data: " + JSON.stringify({ type: "snapshot", session }) + "\n\n" })
    })
    await use(history)
  }, { auto: true }],
})

export async function openPickerSection(page: Page, section: "模型" | "推理等级") {
  await page.getByRole("button", { name: /^选择模型/ }).click()
  await page.getByRole("menuitem", { name: new RegExp("^" + section) }).click()
}

export async function chooseModel(page: Page, name: string) {
  await openPickerSection(page, "模型")
  await page.getByRole("menuitemradio", { name, exact: true }).click()
  await expect(page.getByRole("button", { name: `选择模型，当前为 ${name}` })).toBeVisible()
}
