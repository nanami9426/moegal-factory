import { useCallback, useEffect, useRef, useState } from "react"
import { isModelOption, type ModelOption } from "./use-model-catalog"

export interface Turn {
  id: string
  user: string
  assistant: string
  model: ModelOption
}

export interface SessionSummary {
  session_id: string
  title: string
  updated_at: string
  title_pending: boolean
}

function isSummary(value: unknown): value is SessionSummary {
  return !!value && typeof value === "object"
    && "session_id" in value && typeof value.session_id === "string"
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
    && "model" in value && isModelOption(value.model)
}

export function useSessions() {
  const [sessions, setSessions] = useState<SessionSummary[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(false)
  const active = useRef<AbortController | null>(null)

  const refresh = useCallback(async () => {
    active.current?.abort()
    const request = new AbortController()
    active.current = request
    try {
      const response = await fetch("/sessions", { signal: request.signal, cache: "no-store" })
      if (!response.ok) throw new Error("History unavailable")
      const data = await response.json()
      if (!Array.isArray(data?.sessions) || !data.sessions.every(isSummary)) throw new Error("Invalid history")
      if (!request.signal.aborted) {
        setSessions(data.sessions)
        setError(false)
      }
    } catch {
      if (!request.signal.aborted) setError(true)
    } finally {
      if (!request.signal.aborted) setLoading(false)
    }
  }, [])

  useEffect(() => {
    void refresh()
    window.addEventListener("focus", refresh)
    return () => {
      window.removeEventListener("focus", refresh)
      active.current?.abort()
    }
  }, [refresh])

  useEffect(() => {
    if (error || !sessions.some(session => session.title_pending)) return
    const timer = window.setTimeout(refresh, 1500)
    return () => window.clearTimeout(timer)
  }, [sessions, error, refresh])

  return { sessions, loading, error, refresh }
}
