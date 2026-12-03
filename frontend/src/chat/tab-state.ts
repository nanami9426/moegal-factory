import { useCallback, useRef, useState } from "react"
import { isSubmission, type Submission } from "./submissions"

interface TabState {
  sessionId: string | null
  workspaceId?: string | null
  drafts: Record<string, string>
  outbox: Record<string, Submission>
  modelId?: string | null
}

export const homeDraftKey = "home"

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

export function useTabState(userId: string) {
  const storageKey = "moegal.chat.v3." + userId
  const [tab, setTab] = useState(() => restoreTab(storageKey))
  const current = useRef(tab)
  const [storageUnavailable, setStorageUnavailable] = useState(false)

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

  return { tab, current, save, storageUnavailable }
}
