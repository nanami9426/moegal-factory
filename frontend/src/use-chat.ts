import { useEffect, useRef, useState } from "react"
import { isModelOption, useModelCatalog, type ModelOption } from "./use-model-catalog"

export interface Turn {
  id: string
  user: string
  assistant: string
  model?: ModelOption
}

interface Chat {
  sessionId: string | null
  turns: Turn[]
  draft: string
  expired: boolean
  // Older tabs have no preference. A null preference requires an explicit re-selection.
  modelId?: string | null
}

const storageKey = "moegal.chat.v1"

function emptyChat(): Chat {
  return { sessionId: null, turns: [], draft: "", expired: false }
}

function isTurn(value: unknown): value is Turn {
  return value !== null && typeof value === "object"
    && "id" in value && typeof value.id === "string"
    && "user" in value && typeof value.user === "string"
    && "assistant" in value && typeof value.assistant === "string"
    && (!("model" in value) || isModelOption(value.model))
}

function restoreChat(): Chat {
  try {
    const raw = sessionStorage.getItem(storageKey)
    if (raw) {
      const data = JSON.parse(raw)
      if (data && (data.sessionId === null || typeof data.sessionId === "string")
        && Array.isArray(data.turns) && data.turns.every(isTurn)
        && typeof data.draft === "string" && typeof data.expired === "boolean"
        && (data.modelId == null || typeof data.modelId === "string")) {
        return data
      }
    }
  } catch {
    // Private browsing and invalid saved data both allow a fresh conversation.
  }
  return emptyChat()
}

export function useChat() {
  const [chat, setChat] = useState(restoreChat)
  const [pending, setPending] = useState<Omit<Turn, "assistant"> | null>(null)
  const [error, setError] = useState("")
  const [storageUnavailable, setStorageUnavailable] = useState(false)
  const activeRequest = useRef<AbortController | null>(null)
  const models = useModelCatalog()
  const defaultId = models.catalog?.default_model
  const modelId = chat.modelId === undefined ? defaultId : chat.modelId
  const selectedModel = models.catalog?.models.find(item => item.id === modelId)

  useEffect(() => {
    if (defaultId) {
      setChat(current => current.modelId === undefined ? { ...current, modelId: defaultId } : current)
    }
  }, [defaultId])

  useEffect(() => {
    try {
      sessionStorage.setItem(storageKey, JSON.stringify(chat))
      setStorageUnavailable(false)
    } catch {
      setStorageUnavailable(true)
    }
  }, [chat])

  useEffect(() => () => {
    activeRequest.current?.abort()
    activeRequest.current = null
  }, [])

  function setDraft(draft: string) {
    setChat(current => ({ ...current, draft }))
    setError("")
  }

  function selectModel(modelId: string) {
    setChat(current => ({ ...current, modelId }))
    setError("")
  }

  function newChat() {
    activeRequest.current?.abort()
    activeRequest.current = null
    setChat(current => ({ ...emptyChat(), modelId: current.modelId }))
    setPending(null)
    setError("")
  }

  async function send() {
    const user = chat.draft.trim()
    if (!user || activeRequest.current || chat.expired || !selectedModel) return

    const controller = new AbortController()
    const turn = { id: crypto.randomUUID(), user, model: selectedModel }
    activeRequest.current = controller
    setPending(turn)
    setError("")

    try {
      const response = await fetch("/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message: user, session_id: chat.sessionId ?? undefined, model: selectedModel.id }),
        signal: controller.signal,
      })
      if (controller.signal.aborted) return
      if (response.status === 404 && chat.sessionId) {
        setChat(current => ({ ...current, expired: true }))
        return
      }
      if (!response.ok) {
        if (response.status === 422) {
          const problem = await response.json()
          if (controller.signal.aborted) return
          if (problem?.detail?.code === "model_unavailable") {
            setChat(current => ({ ...current, modelId: null }))
            void models.refresh()
            return
          }
        }
        setError("暂时无法获取回复。你可以重试或编辑消息。")
        return
      }

      const data = await response.json()
      if (controller.signal.aborted) return
      if (typeof data?.reply !== "string" || !data.reply.trim()
        || typeof data.session_id !== "string" || !data.session_id
        || (chat.sessionId && data.session_id !== chat.sessionId)) {
        setError("收到的回复不完整，请重试。")
        return
      }
      setChat(current => ({
        ...current,
        sessionId: data.session_id,
        turns: [...current.turns, { ...turn, assistant: data.reply }],
        draft: "",
        expired: false,
      }))
    } catch {
      if (!controller.signal.aborted) setError("连接中断，请检查本地聊天服务后重试。")
    } finally {
      if (activeRequest.current === controller) {
        activeRequest.current = null
        setPending(null)
      }
    }
  }

  return { ...chat, pending, error, storageUnavailable, setDraft, newChat, send, models, selectedModel, selectModel }
}
