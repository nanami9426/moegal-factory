import { useAccount } from "@/auth/session"
import { useCallback, useEffect, useRef, useState } from "react"
import { byActivity, isSummary, sessionPath, type SessionSummary } from "./session"

export function useSessions(subscribedId: string | null) {
  const { request: accountFetch, user } = useAccount()
  const renames = useRef<BroadcastChannel | null>(null)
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

  const upsert = useCallback(({
    session_id, workspace_id, last_execution_environment, title, updated_at, title_pending,
  }: SessionSummary) => {
    if (removed.current.has(session_id)) return
    lastUpdate.current.set(session_id, ++revision.current)
    setSessions(rows => byActivity([
      { session_id, workspace_id, last_execution_environment, title, updated_at, title_pending },
      ...rows.filter(row => row.session_id !== session_id),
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
    if (typeof BroadcastChannel === "undefined") return
    const channel = new BroadcastChannel("moegal.renamed-sessions." + user.id)
    renames.current = channel
    channel.onmessage = () => { void refresh() }
    return () => { channel.close(); renames.current = null }
  }, [refresh, user.id])

  async function rename(id: string, title: string): Promise<void> {
    const response = await accountFetch(sessionPath(id), {
      method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ title }),
    })
    if (!response.ok) throw new Error("Rename failed")
    const summary = await response.json()
    if (!isSummary(summary) || summary.session_id !== id) throw new Error("Invalid session summary")
    upsert(summary)
    renames.current?.postMessage(id)
  }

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

  const savedIds = new Set(sessions.map(session => session.session_id))
  return { sessions, savedIds, loading, error, refresh, upsert, remove, wasRemoved, rename }
}
