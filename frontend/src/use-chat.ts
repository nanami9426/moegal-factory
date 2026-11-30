import { useCallback, useEffect, useRef, useState } from "react"
import { useModelCatalog } from "./use-model-catalog"
import { isTurn, useSessions, type Turn } from "./use-sessions"

interface TabState {
  sessionId: string | null
  drafts: Record<string, string>
  modelId?: string | null
}

type PendingTurn = Omit<Turn, "assistant">
type DetailStatus = "ready" | "loading" | "error" | "missing"
const storageKey = "moegal.chat.v2"

function restoreTab(): TabState {
  try {
    // Browsers can copy sessionStorage to a newly opened tab, but only reload/back should resume it.
    const [navigation] = performance.getEntriesByType("navigation") as PerformanceNavigationTiming[]
    const raw = navigation?.type === "navigate" ? null : sessionStorage.getItem(storageKey)
    if (raw) {
      const data = JSON.parse(raw)
      if (data && (data.sessionId === null || typeof data.sessionId === "string")
        && data.drafts && typeof data.drafts === "object" && !Array.isArray(data.drafts)
        && Object.values(data.drafts).every(value => typeof value === "string")
        && (data.modelId == null || typeof data.modelId === "string")) return data
    }
  } catch { /* Start with an empty tab when storage is unavailable. */ }
  return { sessionId: null, drafts: {} }
}

export function useChat() {
  const [tab, setTab] = useState(restoreTab)
  const [turns, setTurns] = useState<Turn[]>([])
  const [detailStatus, setDetailStatus] = useState<DetailStatus>(tab.sessionId ? "loading" : "ready")
  const [pending, setPending] = useState<PendingTurn | null>(null)
  const [error, setError] = useState("")
  const [storageUnavailable, setStorageUnavailable] = useState(false)
  const initialId = useRef(tab.sessionId)
  const blankView = useRef("blank")
  const view = useRef(tab.sessionId ?? blankView.current)
  const navigation = useRef(0)
  const detailRequest = useRef<AbortController | null>(null)
  const sends = useRef(new Map<string, { controller: AbortController; turn: PendingTurn }>())
  const history = useSessions()
  const models = useModelCatalog()
  const defaultId = models.catalog?.default_model
  const modelId = tab.modelId === undefined ? defaultId : tab.modelId
  const selectedModel = models.catalog?.models.find(item => item.id === modelId)
  const draft = tab.drafts[tab.sessionId ?? ""] ?? ""

  const loadDetail = useCallback(async (id: string) => {
    detailRequest.current?.abort()
    const request = new AbortController()
    detailRequest.current = request
    setDetailStatus("loading")
    try {
      const response = await fetch(`/sessions/${encodeURIComponent(id)}`, { signal: request.signal, cache: "no-store" })
      if (request.signal.aborted) return
      if (response.status === 404) {
        setDetailStatus("missing")
        return
      }
      if (!response.ok) throw new Error("Session unavailable")
      const data = await response.json()
      if (data?.session_id !== id || !Array.isArray(data.turns) || !data.turns.every(isTurn)) {
        throw new Error("Invalid conversation")
      }
      if (request.signal.aborted) return
      const saved: Turn[] = data.turns
      setTurns(saved)
      const lastModel = saved.at(-1)?.model.id
      setTab(current => current.modelId === undefined && lastModel ? { ...current, modelId: lastModel } : current)
      setDetailStatus("ready")
    } catch {
      if (!request.signal.aborted) setDetailStatus("error")
    }
  }, [])

  useEffect(() => {
    if (initialId.current) void loadDetail(initialId.current)
    const outstanding = sends.current
    return () => {
      detailRequest.current?.abort()
      for (const item of outstanding.values()) item.controller.abort()
    }
  }, [loadDetail])

  useEffect(() => {
    if (defaultId) setTab(current => !current.sessionId && current.modelId === undefined
      ? { ...current, modelId: defaultId } : current)
  }, [defaultId, tab.sessionId])

  useEffect(() => {
    try {
      sessionStorage.setItem(storageKey, JSON.stringify(tab))
      setStorageUnavailable(false)
    } catch {
      setStorageUnavailable(true)
    }
  }, [tab])

  function setDraft(value: string) {
    setTab(current => ({ ...current, drafts: { ...current.drafts, [current.sessionId ?? ""]: value } }))
    setError("")
  }

  function selectModel(id: string) {
    setTab(current => ({ ...current, modelId: id }))
    setError("")
  }

  function openSession(id: string) {
    navigation.current++
    view.current = id
    setTurns([])
    setPending(sends.current.get(id)?.turn ?? null)
    setError("")
    setTab(current => ({ ...current, sessionId: id, modelId: current.sessionId === id ? current.modelId : undefined }))
    void loadDetail(id)
  }

  function newChat() {
    navigation.current++
    detailRequest.current?.abort()
    const clearDraft = view.current === blankView.current || sends.current.has(blankView.current)
    blankView.current = `blank-${crypto.randomUUID()}`
    view.current = blankView.current
    setTab(current => {
      const drafts = { ...current.drafts }
      if (clearDraft) delete drafts[""]
      return { ...current, sessionId: null, drafts }
    })
    setDetailStatus("ready")
    setTurns([])
    setPending(null)
    setError("")
  }

  async function send() {
    const user = draft.trim()
    const key = view.current
    if (!user || sends.current.has(key) || detailStatus !== "ready" || !selectedModel) return
    const generation = navigation.current
    const controller = new AbortController()
    const turn = { id: crypto.randomUUID(), user, model: selectedModel }
    sends.current.set(key, { controller, turn })
    setPending(turn)
    setError("")

    try {
      const response = await fetch("/chat", {
        method: "POST", headers: { "Content-Type": "application/json" }, signal: controller.signal,
        body: JSON.stringify({ message: user, session_id: tab.sessionId ?? undefined, model: selectedModel.id }),
      })
      if (controller.signal.aborted) return
      if (!response.ok) {
        if (view.current !== key) return
        if (response.status === 404 && tab.sessionId) {
          detailRequest.current?.abort()
          setDetailStatus("missing")
          void history.refresh()
        } else if (response.status === 409 && tab.sessionId) {
          void loadDetail(tab.sessionId)
          setError("会话已更新，请核对消息后重试。")
        } else if (response.status === 422 && (await response.json())?.detail?.code === "model_unavailable") {
          if (view.current !== key || controller.signal.aborted) return
          setTab(current => ({ ...current, modelId: null }))
          void models.refresh()
        } else {
          if (view.current === key) setError("暂时无法获取回复。你可以重试或编辑消息。")
        }
        return
      }

      const data = await response.json()
      if (controller.signal.aborted) return
      if (typeof data?.reply !== "string" || !data.reply.trim() || typeof data.session_id !== "string"
        || !data.session_id || (tab.sessionId && data.session_id !== tab.sessionId)) {
        if (view.current === key) setError("收到的回复不完整，请重试。")
        return
      }
      const stillHere = view.current === key
      const sourceId = tab.sessionId
      const ownsDraft = sourceId !== null || blankView.current === key
      setTab(current => {
        const drafts = { ...current.drafts }
        if (ownsDraft && drafts[sourceId ?? ""]?.trim() === user) {
          delete drafts[sourceId ?? ""]
        }
        return { ...current, sessionId: stillHere ? data.session_id : current.sessionId, drafts }
      })
      if (stillHere) {
        view.current = data.session_id
        setPending(null)
        if (generation === navigation.current) {
          setTurns(current => [...current, { ...turn, assistant: data.reply }])
        }
        // Another tab may have saved a turn since this session was opened.
        if (sourceId) void loadDetail(sourceId)
      }
      void history.refresh()
    } catch {
      if (!controller.signal.aborted && view.current === key) setError("连接中断，请检查本地聊天服务后重试。")
    } finally {
      sends.current.delete(key)
      if (!controller.signal.aborted && view.current === key) setPending(null)
    }
  }

  return {
    sessionId: tab.sessionId, turns, draft, pending, error, detailStatus, storageUnavailable,
    setDraft, newChat, openSession, send, history, models, selectedModel, selectModel,
    reloadDetail: () => { if (tab.sessionId) void loadDetail(tab.sessionId) },
  }
}
