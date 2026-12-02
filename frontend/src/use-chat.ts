import { useCallback, useEffect, useRef, useState } from "react"
import { isModelOption, useModelCatalog, type ModelOption } from "./use-model-catalog"
import { byActivity, isDetail, useSessions, type SessionDetail, type Turn } from "./use-sessions"

import { useAccount } from "./auth/session"
import type { useProjects } from "./workspaces/projects"

interface Submission {
  id: string
  user: string
  model: ModelOption
  create: boolean
  attempt: number
  workspaceId?: string | null
  sentAt: string
}

interface TabState {
  sessionId: string | null
  workspaceId?: string | null
  drafts: Record<string, string>
  outbox: Record<string, Submission>
  modelId?: string | null
}

type DetailStatus = "ready" | "loading" | "error" | "missing"
const homeDraftKey = "home"

function isSubmission(value: unknown): value is Submission {
  return !!value && typeof value === "object"
    && "id" in value && typeof value.id === "string" && "user" in value && typeof value.user === "string"
    && "model" in value && isModelOption(value.model) && "create" in value && typeof value.create === "boolean"
    && (!("workspaceId" in value) || value.workspaceId == null || typeof value.workspaceId === "string")
    && "attempt" in value && Number.isInteger(value.attempt) && "sentAt" in value && typeof value.sentAt === "string"
}

function restoreTab(storageKey: string): TabState {
  try {
    const [navigation] = performance.getEntriesByType("navigation") as PerformanceNavigationTiming[]
    const raw = navigation?.type === "navigate" ? null : sessionStorage.getItem(storageKey)
    if (raw) {
      const data = JSON.parse(raw)
      if (data && (data.sessionId === null || typeof data.sessionId === "string")
        && (data.workspaceId == null || typeof data.workspaceId === "string")
        && data.drafts && typeof data.drafts === "object" && !Array.isArray(data.drafts)
        && Object.values(data.drafts).every(value => typeof value === "string")
        && (data.modelId == null || typeof data.modelId === "string")
        && (data.outbox === undefined || (data.outbox && typeof data.outbox === "object"
          && !Array.isArray(data.outbox) && Object.values(data.outbox).every(isSubmission)))) {
        // Older tabs kept a separate welcome-page draft for each project and one for ordinary chats.
        if (!(homeDraftKey in data.drafts)) {
          const legacyKey = !data.sessionId && data.workspaceId ? "project:" + data.workspaceId : ""
          data.drafts[homeDraftKey] = data.drafts[legacyKey] ?? ""
          delete data.drafts[legacyKey]
        }
        return { ...data, outbox: data.outbox ?? {} }
      }
    }
  } catch { /* Storage can be unavailable in a private tab. */ }
  return { sessionId: null, drafts: { [homeDraftKey]: "" }, outbox: {} }
}

function firstTitle(user: string) {
  const chars = Array.from(user.trim().replace(/\s+/gu, " "))
  return chars.slice(0, 24).join("") + (chars.length > 24 ? "…" : "")
}

function sessionPath(id: string) {
  return "/sessions/" + encodeURIComponent(id)
}

function includesSubmission(detail: SessionDetail, pending: Submission) {
  if (pending.create && (detail.workspace_id ?? null) !== (pending.workspaceId ?? null)) return false
  return detail.turns.some(turn => turn.id === pending.id && ((turn.attempt ?? 1) > pending.attempt
    || ((turn.attempt ?? 1) === pending.attempt && turn.user === pending.user && turn.model.id === pending.model.id)))
}

export function useChat(projects: Pick<ReturnType<typeof useProjects>, "items" | "loaded" | "removed">) {
  const { user, request: accountFetch } = useAccount()
  const storageKey = "moegal.chat.v3." + user.id
  const [tab, setTab] = useState(() => restoreTab(storageKey))
  const current = useRef(tab)
  const [detail, setDetail] = useState<SessionDetail | null>(null)
  const [detailStatus, setDetailStatus] = useState<DetailStatus>(tab.sessionId ? "loading" : "ready")
  const [connection, setConnection] = useState(0)
  const [errors, setErrors] = useState<Record<string, string>>({})
  const [storageUnavailable, setStorageUnavailable] = useState(false)
  const detailRequest = useRef<AbortController | null>(null)
  const sends = useRef(new Map<string, AbortController>())
  const deletions = useRef<BroadcastChannel | null>(null)
  const id = tab.sessionId
  const visible = detail?.session_id === id ? detail : null
  const needsStream = !!visible && detailStatus !== "missing"
    && (visible.title_pending || visible.turns.some(turn => turn.status === "streaming"))
  const history = useSessions(needsStream ? id : null)
  const { upsert, remove, wasRemoved, refresh: refreshHistory } = history
  const models = useModelCatalog()
  const refreshModels = models.refresh

  // The selection and unacknowledged PUT must survive a reload in the very same event loop turn.
  const save = useCallback((next: TabState) => {
    current.current = next
    try {
      sessionStorage.setItem(storageKey, JSON.stringify(next))
      setStorageUnavailable(false)
    } catch {
      setStorageUnavailable(true)
    }
    setTab(next)
  }, [storageKey])

  const forgetSession = useCallback((id: string) => {
    if (wasRemoved(id)) return
    remove(id)
    sends.current.get(id)?.abort()
    sends.current.delete(id)
    const state = current.current
    const drafts = { ...state.drafts }
    const outbox = { ...state.outbox }
    delete drafts[id]
    delete outbox[id]
    const selected = state.sessionId === id
    save({ ...state, drafts, outbox, sessionId: selected ? null : state.sessionId })
    setErrors(previous => {
      const next = { ...previous }
      delete next[id]
      return next
    })
    if (selected) {
      detailRequest.current?.abort()
      setDetail(null)
      setDetailStatus("ready")
    }
  }, [remove, save, wasRemoved])

  useEffect(() => {
    if (!projects.loaded) return
    const available = new Set(projects.items.map(project => project.id))
    for (const session of history.sessions) {
      if (session.workspace_id && projects.removed.has(session.workspace_id)) forgetSession(session.session_id)
    }
    for (const [id, pending] of Object.entries(current.current.outbox)) {
      if (pending.workspaceId && !available.has(pending.workspaceId)) forgetSession(id)
    }
    const state = current.current
    if (state.workspaceId && !available.has(state.workspaceId)) {
      detailRequest.current?.abort()
      save({ ...state, sessionId: null, workspaceId: null })
      setDetail(null)
      setDetailStatus("ready")
      setErrors(previous => ({ ...previous, [homeDraftKey]: "" }))
    }
  }, [projects.items, projects.loaded, projects.removed, history.sessions, tab.workspaceId, forgetSession, save])

  useEffect(() => {
    if (typeof BroadcastChannel === "undefined") return
    const channel = new BroadcastChannel("moegal.deleted-sessions." + user.id)
    deletions.current = channel
    channel.onmessage = event => { if (typeof event.data === "string") forgetSession(event.data) }
    return () => {
      deletions.current = null
      channel.close()
    }
  }, [forgetSession, user.id])

  async function deleteSession(id: string) {
    const response = await accountFetch(sessionPath(id), { method: "DELETE" })
    if (response.status !== 204) throw new Error("Delete failed")
    forgetSession(id)
    deletions.current?.postMessage(id)
  }

  const applyDetail = useCallback((data: SessionDetail) => {
    if (wasRemoved(data.session_id)) return
    upsert(data)
    let state = current.current
    const id = data.session_id
    const pending = state.outbox[id]
    // A snapshot can confirm delivery before the original PUT response reaches the browser.
    if (pending && includesSubmission(data, pending)) {
      const outbox = { ...state.outbox }
      const drafts = { ...state.drafts }
      delete outbox[id]
      if (drafts[id]?.trim() === pending.user) delete drafts[id]
      state = { ...state, outbox, drafts }
      save(state)
      setErrors(previous => ({ ...previous, [id]: "" }))
      sends.current.get(id)?.abort()
      sends.current.delete(id)
    }
    if (state.sessionId !== data.session_id) return
    if ((state.workspaceId ?? null) !== (data.workspace_id ?? null)) {
      state = { ...state, workspaceId: data.workspace_id ?? null }
      save(state)
    }
    setDetail(data)
    setDetailStatus("ready")
    const last = data.turns.at(-1)
    if (last?.error === "model_unavailable" && (state.modelId === undefined || state.modelId === last.model.id)) {
      save({ ...state, modelId: null })
      void refreshModels()
    } else if (state.modelId === undefined && last) {
      save({ ...state, modelId: last.model.id })
    }
  }, [upsert, save, refreshModels, wasRemoved])

  const loadDetail = useCallback(async (id: string) => {
    detailRequest.current?.abort()
    const request = new AbortController()
    detailRequest.current = request
    try {
      const response = await accountFetch(sessionPath(id), { signal: request.signal, cache: "no-store" })
      if (request.signal.aborted || current.current.sessionId !== id) return
      if (response.status === 404) {
        const body = await response.json().catch(() => null)
        if (request.signal.aborted || current.current.sessionId !== id) return
        if (body?.detail?.code === "session_deleted") forgetSession(id)
        else if (!current.current.outbox[id]?.create) setDetailStatus("missing")
        return
      }
      if (!response.ok) throw new Error("Session unavailable")
      const data = await response.json()
      if (!isDetail(data, id)) throw new Error("Invalid conversation")
      if (!request.signal.aborted && current.current.sessionId === id) applyDetail(data)
    } catch {
      if (!request.signal.aborted && current.current.sessionId === id) setDetailStatus("error")
    }
  }, [accountFetch, applyDetail, forgetSession])

  const put = useCallback(async (id: string, submission: Submission) => {
    if (sends.current.has(id)) return
    const controller = new AbortController()
    sends.current.set(id, controller)
    setErrors(previous => ({ ...previous, [id]: "" }))
    try {
      const response = await accountFetch(sessionPath(id) + "/turns/" + encodeURIComponent(submission.id), {
        method: "PUT", headers: { "Content-Type": "application/json" }, signal: controller.signal,
        body: JSON.stringify({ message: submission.user, model: submission.model.id,
          create_session: submission.create, workspace_id: submission.create ? submission.workspaceId ?? undefined : undefined,
          attempt: submission.attempt }),
      })
      const data = await response.json().catch(() => null)
      if (controller.signal.aborted) return
      const state = current.current
      if (response.ok && isDetail(data, id) && includesSubmission(data, submission)) {
        if (state.sessionId === id) detailRequest.current?.abort()
        applyDetail(data)
      } else if (response.status === 410) {
        forgetSession(id)
      } else if ([404, 409, 422].includes(response.status)) {
        const outbox = { ...state.outbox }
        delete outbox[id]
        const unavailable = response.status === 422 && data?.detail?.code === "model_unavailable"
        const rejectedNew = submission.create && response.status !== 409
        const rollback = rejectedNew && state.sessionId === id && !state.drafts[homeDraftKey]
        if (rejectedNew && !rollback) outbox[id] = submission
        const target = rollback ? homeDraftKey : id
        save({ ...state, outbox, drafts: { ...state.drafts, [target]: submission.user },
          sessionId: rollback && state.sessionId === id ? null : state.sessionId,
          modelId: unavailable && state.sessionId === id ? null : state.modelId })
        if (state.sessionId === id) {
          if (rollback) {
            setDetail(null)
            setDetailStatus("ready")
          }
          else if (response.status === 404) setDetailStatus("missing")
          else if (response.status === 409) void loadDetail(id)
        }
        if (unavailable) void refreshModels()
        if (rejectedNew && !rollback) {
          setErrors(previous => ({ ...previous, [id]: "提问尚未送达，请检查后重试。" }))
        } else if (rollback && response.status === 404 && submission.workspaceId) {
          setErrors(previous => ({ ...previous, [target]: "项目不可用，请重新选择项目。" }))
        } else if (!unavailable && response.status !== 404) {
          const notice = response.status === 409 ? "会话已更新，请核对消息后重试。" : "提问尚未送达，请检查后重试。"
          setErrors(previous => ({ ...previous, [target]: notice }))
        }
        void refreshHistory()
      } else {
        throw new Error("Unconfirmed submission")
      }
    } catch {
      if (!controller.signal.aborted) {
        const state = current.current
        save({ ...state, drafts: { ...state.drafts, [id]: state.drafts[id] || submission.user } })
        setErrors(previous => ({ ...previous, [id]: "暂时无法确认消息是否送达，请重试。" }))
        if (state.sessionId === id) void loadDetail(id)
      }
    } finally {
      if (sends.current.get(id) === controller) sends.current.delete(id)
    }
  }, [accountFetch, applyDetail, forgetSession, loadDetail, refreshHistory, refreshModels, save])

  useEffect(() => {
    save(current.current)
    for (const [id, submission] of Object.entries(current.current.outbox)) void put(id, submission)
    const active = sends.current
    return () => {
      for (const controller of active.values()) controller.abort()
      active.clear()
    }
  }, [put, save])

  useEffect(() => {
    if (id && !current.current.outbox[id]?.create) void loadDetail(id)
    return () => detailRequest.current?.abort()
  }, [id, loadDetail])

  useEffect(() => {
    if (!id || !needsStream) return
    const source = new EventSource(sessionPath(id) + "/events")
    let reconnect: number | undefined
    source.onmessage = message => {
      if (current.current.sessionId !== id) return
      const event = JSON.parse(message.data)
      if (event.type === "deleted" && event.session_id === id) {
        source.close()
        forgetSession(id)
      } else if (event.type === "snapshot" && isDetail(event.session, id)) {
        detailRequest.current?.abort()
        applyDetail(event.session)
      } else if ((event.type === "delta" || event.type === "thinking_delta") && typeof event.text === "string") {
        const field = event.type === "thinking_delta" ? "thinking" : "assistant"
        setDetail(previous => previous?.session_id === id ? { ...previous, turns: previous.turns.map(turn =>
          turn.id === event.turn_id && turn.status === "streaming" ? { ...turn, [field]: (turn[field] ?? "") + event.text } : turn,
        ) } : previous)
      }
    }
    source.onerror = () => {
      if (current.current.sessionId !== id) return
      void loadDetail(id)
      // EventSource retries a broken connection itself, but stops after an unsuccessful HTTP handshake.
      if (source.readyState === EventSource.CLOSED) {
        reconnect = window.setTimeout(() => {
          setConnection(value => value + 1)
        }, 1500)
      }
    }
    return () => {
      window.clearTimeout(reconnect)
      source.onmessage = source.onerror = null
      source.close()
    }
  }, [id, needsStream, connection, applyDetail, forgetSession, loadDetail])

  const defaultId = models.catalog?.default_model
  const modelId = tab.modelId === undefined ? defaultId : tab.modelId
  const selectedModel = models.catalog?.models.find(item => item.id === modelId)
  const key = id ?? homeDraftKey
  const draft = tab.drafts[key] ?? ""
  const error = errors[key] ?? ""
  const unconfirmed = id ? tab.outbox[id] : undefined
  const turns = [...(visible?.turns ?? [])]
  if (unconfirmed && !error) {
    const optimistic: Turn = { ...unconfirmed, status: "streaming", assistant: "" }
    const index = turns.findIndex(t => t.id === unconfirmed.id)
    if (index < 0) turns.push(optimistic)
    else if ((turns[index].attempt ?? 1) < unconfirmed.attempt) turns[index] = optimistic
  }
  const busy = (!!unconfirmed && !error) || turns.some(t => t.status === "streaming")

  function setDraft(value: string) {
    const state = current.current
    const key = state.sessionId ?? homeDraftKey
    save({ ...state, drafts: { ...state.drafts, [key]: value } })
    if (!unconfirmed) setErrors(previous => ({ ...previous, [key]: "" }))
  }

  function openSession(nextId: string) {
    if (current.current.sessionId === nextId) return
    setDetail(null)
    setDetailStatus("loading")
    const workspaceId = history.sessions.find(row => row.session_id === nextId)?.workspace_id
      ?? current.current.outbox[nextId]?.workspaceId ?? null
    save({ ...current.current, sessionId: nextId, workspaceId, modelId: current.current.outbox[nextId]?.model.id })
  }

  function selectWorkspace(workspaceId: string | null) {
    const state = current.current
    if (state.sessionId) return
    const legacyKey = workspaceId ? "project:" + workspaceId : ""
    const drafts = { ...state.drafts }
    if (!drafts[homeDraftKey] && drafts[legacyKey]) {
      drafts[homeDraftKey] = drafts[legacyKey]
      delete drafts[legacyKey]
    }
    save({ ...state, workspaceId, drafts })
    setErrors(previous => ({ ...previous, [homeDraftKey]: "" }))
  }

  function newChat(workspaceId: string | null, { keepDraft = false } = {}) {
    const state = current.current
    const drafts = { ...state.drafts }
    if (!keepDraft) drafts[homeDraftKey] = ""
    save({ ...state, sessionId: null, workspaceId, drafts })
    setDetail(null)
    setDetailStatus("ready")
    setErrors(previous => ({ ...previous, [homeDraftKey]: "" }))
  }

  function send(retry?: Turn) {
    const state = current.current
    const sessionId = state.sessionId ?? crypto.randomUUID()
    const saved = state.outbox[sessionId]
    const user = retry?.user ?? draft.trim()
    if (!selectedModel || !user || busy || sends.current.has(sessionId) || (detailStatus !== "ready" && !saved)) return
    const submission: Submission = {
      id: retry?.id ?? saved?.id ?? crypto.randomUUID(), user, model: selectedModel,
      create: saved?.create ?? !state.sessionId, attempt: retry ? (retry.attempt ?? 1) + 1 : saved?.attempt ?? 1,
      workspaceId: saved ? saved.workspaceId : state.workspaceId ?? null,
      sentAt: saved?.sentAt ?? new Date().toISOString(),
    }
    const drafts = { ...state.drafts }
    if (!retry) {
      if (state.sessionId) delete drafts[state.sessionId]
      else drafts[homeDraftKey] = ""
    }
    save({ ...state, sessionId, modelId: selectedModel.id, drafts, outbox: { ...state.outbox, [sessionId]: submission } })
    void put(sessionId, submission)
  }

  const provisional = Object.entries(tab.outbox)
    .filter(([key, pending]) => pending.create && !history.sessions.some(row => row.session_id === key))
    .map(([key, pending]) => ({ session_id: key, workspace_id: pending.workspaceId, title: firstTitle(pending.user), updated_at: pending.sentAt, title_pending: true }))

  return {
    sessionId: id, workspaceId: tab.workspaceId ?? null, turns, draft, busy, error, detailStatus: unconfirmed?.create ? "ready" : detailStatus, storageUnavailable,
    setDraft, newChat, selectWorkspace, openSession, deleteSession, send: () => send(), retryTurn: (turn: Turn) => send(turn),
    history: { ...history, sessions: provisional.length ? byActivity([...provisional, ...history.sessions]) : history.sessions },
    models, selectedModel,
    selectModel: (modelId: string) => save({ ...current.current, modelId }),
    reloadDetail: () => { if (id) void loadDetail(id) },
  }
}
