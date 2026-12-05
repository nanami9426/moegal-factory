import { useCallback, useEffect, useRef, useState } from "react"
import { useAccount } from "@/auth/session"
import { useModelCatalog } from "@/models/use-model-catalog"
import type { useProjects } from "@/workspaces/use-projects"
import { byActivity, isDetail, isStopReceipt, sessionPath, type SessionDetail, type StopReceipt, type Turn } from "./session"
import { includesSubmission, submitTurn, type Submission } from "./submissions"
import { homeDraftKey, useTabState } from "./tab-state"
import { useSessionStream } from "./use-session-stream"
import { useSessions } from "./use-sessions"

type DetailStatus = "ready" | "loading" | "error" | "missing"

function firstTitle(user: string) {
  const chars = Array.from(user.trim().replace(/\s+/gu, " "))
  return chars.slice(0, 24).join("") + (chars.length > 24 ? "…" : "")
}

export function useChat(projects: Pick<ReturnType<typeof useProjects>, "items" | "loaded" | "removed">) {
  const { user, request: accountFetch } = useAccount()
  const { tab, current, save, storageUnavailable } = useTabState(user.id)
  const [detail, setDetail] = useState<SessionDetail | null>(null)
  const [detailStatus, setDetailStatus] = useState<DetailStatus>(tab.sessionId ? "loading" : "ready")
  const [errors, setErrors] = useState<Record<string, string>>({})
  const detailRequest = useRef<AbortController | null>(null)
  const sends = useRef(new Map<string, AbortController>())
  const deletions = useRef<BroadcastChannel | null>(null)
  const id = tab.sessionId
  const visible = detail?.session_id === id ? detail : null
  const needsStream = !!visible && detailStatus !== "missing"
    && (visible.title_pending || visible.tasks_pending || visible.last_stop?.outcome === "stopping"
      || !!visible.queued_messages?.length || visible.turns.some(turn => turn.status === "streaming"))
  const history = useSessions(needsStream ? id : null)
  const { upsert, remove, wasRemoved, refresh: refreshHistory } = history
  const models = useModelCatalog()
  const refreshModels = models.refresh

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
      delete outbox[id]
      state = { ...state, outbox }
      if (pending.uncertain === "restored-draft" && state.drafts[id]?.trim() === pending.user) {
        const drafts = { ...state.drafts }
        delete drafts[id]
        state = { ...state, drafts }
      }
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
      const receipt = await submitTurn(accountFetch, id, submission, controller.signal)
      if (controller.signal.aborted) return
      const state = current.current
      if (receipt.kind === "confirmed") {
        if (state.sessionId === id) detailRequest.current?.abort()
        applyDetail(receipt.detail)
      } else if (receipt.kind === "deleted") {
        forgetSession(id)
      } else if (receipt.kind === "cancelled") {
        const outbox = { ...state.outbox }
        delete outbox[id]
        save({ ...state, outbox })
        if (state.sessionId === id) void loadDetail(id)
      } else {
        const { status, modelUnavailable: unavailable } = receipt
        const outbox = { ...state.outbox }
        delete outbox[id]
        const rejectedNew = submission.create && status !== 409
        const rollback = rejectedNew && state.sessionId === id && !state.drafts[homeDraftKey]
        if (rejectedNew && !rollback) outbox[id] = submission
        const target = rollback ? homeDraftKey : id
        save({ ...state, outbox, drafts: { ...state.drafts, [target]: state.drafts[target] || submission.user },
          sessionId: rollback && state.sessionId === id ? null : state.sessionId,
          modelId: unavailable && state.sessionId === id ? null : state.modelId })
        if (state.sessionId === id) {
          if (rollback) {
            setDetail(null)
            setDetailStatus("ready")
          }
          else if (status === 404) setDetailStatus("missing")
          else if (status === 409) void loadDetail(id)
        }
        if (unavailable) void refreshModels()
        if (rejectedNew && !rollback) {
          setErrors(previous => ({ ...previous, [id]: "提问尚未送达，请检查后重试。" }))
        } else if (rollback && status === 404 && submission.workspaceId) {
          setErrors(previous => ({ ...previous, [target]: "项目不可用，请重新选择项目。" }))
        } else if (!unavailable && status !== 404) {
          const notice = status === 409 ? "会话已更新，请核对消息后重试。" : "提问尚未送达，请检查后重试。"
          setErrors(previous => ({ ...previous, [target]: notice }))
        }
        void refreshHistory()
      }
    } catch {
      if (!controller.signal.aborted) {
        const state = current.current
        const restored = !state.drafts[id] || state.outbox[id]?.uncertain === "restored-draft"
        save({ ...state, drafts: { ...state.drafts, [id]: state.drafts[id] || submission.user },
          outbox: { ...state.outbox, [id]: { ...submission, uncertain: restored ? "restored-draft" : "keep-draft" } } })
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

  useSessionStream(needsStream ? id : null, {
    isSelected: sessionId => current.current.sessionId === sessionId,
    onSnapshot: data => {
      detailRequest.current?.abort()
      applyDetail(data)
    },
    onDelta: (sessionId, turnId, field, text) => {
      setDetail(previous => previous?.session_id === sessionId ? { ...previous, turns: previous.turns.map(turn =>
        turn.id === turnId && turn.status === "streaming" ? { ...turn, [field]: (turn[field] ?? "") + text } : turn,
      ) } : previous)
    },
    onDeleted: forgetSession,
    onDisconnect: loadDetail,
  })

  const defaultId = models.catalog?.default_model
  const modelId = tab.modelId === undefined ? defaultId : tab.modelId
  const selectedModel = models.catalog?.models.find(item => item.id === modelId)
  const key = id ?? homeDraftKey
  const draft = tab.drafts[key] ?? ""
  const error = errors[key] ?? ""
  const unconfirmed = id ? tab.outbox[id] : undefined
  const turns = [...(visible?.turns ?? [])]
  if (unconfirmed && !error && !unconfirmed.queueExpected) {
    const optimistic: Turn = { ...unconfirmed, created_at: unconfirmed.sentAt, status: "streaming", assistant: "" }
    const index = turns.findIndex(t => t.id === unconfirmed.id)
    if (index < 0) turns.push(optimistic)
    else if ((turns[index].attempt ?? 1) < unconfirmed.attempt) turns[index] = { ...turns[index], ...optimistic, created_at: turns[index].created_at }
  }
  const stopping = visible?.last_stop?.outcome === "stopping"
  const busy = stopping || (!!unconfirmed && !error) || !!visible?.queued_messages?.length || turns.some(t => t.status === "streaming")

  async function stopChat(operation: string): Promise<StopReceipt> {
    if (!id) throw new Error("会话不存在。")
    const response = await accountFetch(sessionPath(id) + "/stops/" + encodeURIComponent(operation), { method: "PUT" })
    if (!response.ok) throw new Error("暂时无法确认中止结果，请重试。")
    const receipt = await response.json()
    if (!isStopReceipt(receipt)) throw new Error("无法读取中止结果。")
    if (current.current.sessionId === id) {
      // SSE 可能比 HTTP 回执先到，已经确认的最终状态不能退回“正在中止”。
      setDetail(previous => previous?.session_id === id && !(previous.last_stop?.id === receipt.id
        && previous.last_stop.outcome !== "stopping") ? { ...previous, last_stop: receipt } : previous)
      void loadDetail(id)
    }
    return receipt
  }

  async function cancelQueued(messageId: string, restore: boolean) {
    if (!id) return false
    const message = visible?.queued_messages?.find(item => item.id === messageId)
    if (!message) return false
    const response = await accountFetch(sessionPath(id) + "/queued-messages/" + encodeURIComponent(messageId), { method: "DELETE" })
    if (response.status === 409) {
      if (current.current.sessionId === id) void loadDetail(id)
      throw new Error("消息已开始处理。")
    }
    if (!response.ok) throw new Error("取消失败，请重试。")
    const state = current.current
    if (restore && !wasRemoved(id)) save({ ...state, drafts: { ...state.drafts, [id]: message.user } })
    if (state.sessionId === id) {
      setDetail(previous => previous?.session_id === id ? { ...previous,
        queued_messages: previous.queued_messages?.filter(item => item.id !== messageId) } : previous)
    }
    return state.sessionId === id
  }

  function setDraft(value: string) {
    const state = current.current
    const key = state.sessionId ?? homeDraftKey
    const outbox = state.outbox[key]?.uncertain === "restored-draft"
      ? { ...state.outbox, [key]: { ...state.outbox[key], uncertain: "keep-draft" as const } } : state.outbox
    save({ ...state, outbox, drafts: { ...state.drafts, [key]: value } })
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
    if (saved?.uncertain && error && !retry) {
      void put(sessionId, saved)
      return
    }
    const user = retry?.user ?? draft.trim()
    if (!selectedModel || !user || (retry && busy) || (saved && !error) || sends.current.has(sessionId)
      || (detailStatus !== "ready" && !saved)) return
    const submission: Submission = {
      id: retry?.id ?? saved?.id ?? crypto.randomUUID(), user, model: selectedModel,
      create: saved?.create ?? !state.sessionId, attempt: retry ? (retry.attempt ?? 1) + 1 : saved?.attempt ?? 1,
      workspaceId: saved ? saved.workspaceId : state.workspaceId ?? null,
      queueExpected: saved?.queueExpected ?? (busy && !retry),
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
    submitting: !!unconfirmed && !error,
    needsDeliveryRetry: !!error && !!unconfirmed?.uncertain && draft.trim() !== unconfirmed.user,
    queuedMessages: visible?.queued_messages ?? [], cancelQueued, stopChat, lastStop: visible?.last_stop,
    hasLiveReply: visible?.turns.some(turn => turn.status === "streaming"),
    setDraft, newChat, selectWorkspace, openSession, deleteSession, send: () => send(), retryTurn: (turn: Turn) => send(turn),
    history: { ...history, sessions: provisional.length ? byActivity([...provisional, ...history.sessions]) : history.sessions },
    models, selectedModel, tasksLoaded: !!visible || !!unconfirmed?.create, unattachedTasks: visible?.unattached_tasks ?? [],
    selectModel: (modelId: string) => save({ ...current.current, modelId }),
    reloadDetail: async () => { if (id && current.current.sessionId === id) await loadDetail(id) },
  }
}
