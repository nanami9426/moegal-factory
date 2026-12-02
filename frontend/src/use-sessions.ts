import { useAccount } from "./auth/session"
import { useCallback, useEffect, useRef, useState } from "react"
import { isModelOption, type ModelOption } from "./use-model-catalog"

export interface Turn {
  id: string
  user: string
  assistant: string
  thinking?: string
  model: ModelOption
  status?: "streaming" | "completed" | "failed"
  attempt?: number
  error?: string | null
  thinking_started_at?: string | null
}

export interface SessionSummary {
  session_id: string
  workspace_id?: string | null
  title: string
  updated_at: string
  title_pending: boolean
}

export interface SessionDetail extends SessionSummary {
  turns: Turn[]
}

function isSummary(value: unknown): value is SessionSummary {
  return !!value && typeof value === "object"
    && "session_id" in value && typeof value.session_id === "string"
    && (!("workspace_id" in value) || value.workspace_id == null || typeof value.workspace_id === "string")
    && "title" in value && typeof value.title === "string"
    && "updated_at" in value && typeof value.updated_at === "string"
    && Number.isFinite(Date.parse(value.updated_at))
    && "title_pending" in value && typeof value.title_pending === "boolean"
}

export function isTurn(value: unknown): value is Turn {
  return !!value && typeof value === "object"
    && "id" in value && typeof value.id === "string"
    && "user" in value && typeof value.user === "string"
    && "assistant" in value && typeof value.assistant === "string"
    && (!("thinking" in value) || typeof value.thinking === "string")
    && "model" in value && isModelOption(value.model)
    && (!("status" in value) || ["streaming", "completed", "failed"].includes(String(value.status)))
    && (!("attempt" in value) || (Number.isInteger(value.attempt) && Number(value.attempt) >= 1))
    && (!("thinking_started_at" in value) || value.thinking_started_at === null
      || (typeof value.thinking_started_at === "string" && Number.isFinite(Date.parse(value.thinking_started_at))))
}

export function isDetail(value: unknown, id: string): value is SessionDetail {
  return isSummary(value) && value.session_id === id
    && "turns" in value && Array.isArray(value.turns) && value.turns.every(isTurn)
}

export function byActivity(rows: SessionSummary[]) {
  return rows.sort((a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at))
}

export function useSessions(subscribedId: string | null) {
  const { request: accountFetch } = useAccount()
  const [sessions, setSessions] = useState<SessionSummary[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(false)
  const active = useRef<AbortController | null>(null)
  const revision = useRef(0)
  const lastUpdate = useRef(new Map<string, number>())
  const removed = useRef(new Set<string>())

  const wasRemoved = useCallback((id: string) => removed.current.has(id), [])
  const remove = useCallback((id: string) => {
    removed.current.add(id)
    lastUpdate.current.delete(id)
    setSessions(rows => rows.filter(row => row.session_id !== id))
  }, [])

  const upsert = useCallback(({ session_id, workspace_id, title, updated_at, title_pending }: SessionSummary) => {
    if (removed.current.has(session_id)) return
    lastUpdate.current.set(session_id, ++revision.current)
    setSessions(rows => byActivity([
      { session_id, workspace_id, title, updated_at, title_pending }, ...rows.filter(row => row.session_id !== session_id),
    ]))
  }, [])

  const refresh = useCallback(async () => {
    active.current?.abort()
    const request = new AbortController()
    active.current = request
    const started = revision.current
    try {
      const response = await accountFetch("/sessions", { signal: request.signal, cache: "no-store" })
      if (!response.ok) throw new Error("History unavailable")
      const data = await response.json()
      if (!Array.isArray(data?.sessions) || !data.sessions.every(isSummary)) throw new Error("Invalid history")
      if (!request.signal.aborted) {
        setSessions(rows => {
          const newer = rows.filter(row => (lastUpdate.current.get(row.session_id) ?? 0) > started)
          const ids = new Set(newer.map(row => row.session_id))
          return byActivity([...newer, ...data.sessions.filter((row: SessionSummary) =>
            !ids.has(row.session_id) && !removed.current.has(row.session_id))])
        })
        setError(false)
      }
    } catch {
      if (!request.signal.aborted) setError(true)
    } finally {
      if (active.current === request) {
        active.current = null
        if (!request.signal.aborted) setLoading(false)
      }
    }
  }, [accountFetch])

  useEffect(() => {
    void refresh()
    window.addEventListener("focus", refresh)
    return () => {
      window.removeEventListener("focus", refresh)
      active.current?.abort()
    }
  }, [refresh])

  const pendingTitle = sessions.some(session => session.title_pending && session.session_id !== subscribedId)
  useEffect(() => {
    if (!pendingTitle) return
    const timer = window.setInterval(() => { if (!active.current) void refresh() }, 1500)
    return () => window.clearInterval(timer)
  }, [pendingTitle, refresh])

  return { sessions, loading, error, refresh, upsert, remove, wasRemoved }
}
