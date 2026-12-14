import { useCallback, useRef, useState } from "react"
import { isSubmission, type Submission } from "./submissions"

import { isUpload, type UploadRef } from "./session"

interface TabState {
  attachments?: Record<string, UploadRef[]>
  modelSessionId?: string | null
  drafts: Record<string, string>
  compactRequests?: Record<string, string>
  outbox: Record<string, Submission>
  modelId?: string | null
  modelPreview?: boolean | "automatic"
}

export const homeDraftKey = "home"
const storagePrefix = "moegal.chat.v4."

export function clearCopiedChatState() {
  const [navigation] = performance.getEntriesByType("navigation") as PerformanceNavigationTiming[]
  if (!window.opener || window.history.length !== 1 || navigation?.type !== "navigate") return
  // window.open 会复制来源标签页的存储。在首次加载时清理，避免子标签页重发消息或读到原草稿。
  try {
    for (const key of Object.keys(sessionStorage)) {
      if (key.startsWith(storagePrefix)) sessionStorage.removeItem(key)
    }
  } catch { /* 浏览器可能限制标签页存储。 */ }
}

function restoreTab(storageKey: string): TabState {
  try {
    const raw = sessionStorage.getItem(storageKey)
    if (raw) {
      const data = JSON.parse(raw)
      if (data && data.drafts && typeof data.drafts === "object" && !Array.isArray(data.drafts)
        && Object.values(data.drafts).every(value => typeof value === "string")
        && (data.modelId == null || typeof data.modelId === "string")
        && (data.modelSessionId == null || typeof data.modelSessionId === "string")
        && data.outbox && typeof data.outbox === "object" && !Array.isArray(data.outbox)
        && Object.values(data.outbox).every(isSubmission)) {
        const compactRequests = data.compactRequests && typeof data.compactRequests === "object"
          && Object.values(data.compactRequests).every(v => typeof v === "string") ? data.compactRequests : {}
        const attachments = data.attachments && typeof data.attachments === "object" && Object.values(data.attachments).every(
          files => Array.isArray(files) && files.every(isUpload)) ? data.attachments : {}
        return { drafts: data.drafts, attachments, compactRequests, outbox: data.outbox, modelId: data.modelId,
          modelSessionId: data.modelSessionId, modelPreview: data.modelPreview === "automatic" ? "automatic" : data.modelPreview === true }
      }
    }
  } catch { /* 浏览器可能限制标签页存储。 */ }
  return { drafts: { [homeDraftKey]: "" }, outbox: {} }
}

export function useTabState(userId: string) {
  const storageKey = storagePrefix + userId
  const [tab, setTab] = useState(() => restoreTab(storageKey))
  const current = useRef(tab)
  const [storageUnavailable, setStorageUnavailable] = useState(false)

  // 先同步保存待发送记录，确保点发送后立即刷新也能用相同的轮次 ID 重试。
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
