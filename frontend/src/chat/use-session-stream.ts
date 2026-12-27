import { useEffect, useEffectEvent, useState } from "react"
import { useAccount } from "@/auth/session"
import { isDetail, sessionPath, type SessionDetail } from "./session"

interface StreamHandlers {
  isSelected: (id: string) => boolean
  onSnapshot: (session: SessionDetail) => void
  onDelta: (id: string, turnId: string, field: "assistant" | "thinking", text: string) => void
  onDeleted: (id: string) => void
  onDisconnect: (id: string) => void
}

export function useSessionStream(sessionId: string | null, handlers: StreamHandlers) {
  const { api } = useAccount()
  const [connection, setConnection] = useState(0)

  const receive = useEffectEvent((id: string, source: EventSource, message: MessageEvent) => {
    if (!handlers.isSelected(id)) return
    const event = JSON.parse(message.data)
    if (event.type === "deleted" && event.session_id === id) {
      source.close()
      handlers.onDeleted(id)
    } else if (event.type === "snapshot" && isDetail(event.session, id)) {
      handlers.onSnapshot(event.session)
    } else if ((event.type === "delta" || event.type === "thinking_delta") && typeof event.text === "string") {
      handlers.onDelta(id, event.turn_id, event.type === "thinking_delta" ? "thinking" : "assistant", event.text)
    }
  })

  const disconnected = useEffectEvent((id: string, source: EventSource) => {
    if (!handlers.isSelected(id)) return
    handlers.onDisconnect(id)
    // EventSource retries a dropped connection itself but stops after a failed HTTP handshake.
    if (source.readyState === EventSource.CLOSED) {
      return window.setTimeout(() => setConnection(value => value + 1), 1500)
    }
  })

  useEffect(() => {
    if (!sessionId) return
    const source = api.events(sessionPath(sessionId) + "/events")
    let reconnect: number | undefined
    source.onmessage = message => receive(sessionId, source, message)
    source.onerror = () => {
      window.clearTimeout(reconnect)
      reconnect = disconnected(sessionId, source)
    }
    return () => {
      window.clearTimeout(reconnect)
      source.onmessage = source.onerror = null
      source.close()
    }
  }, [api, sessionId, connection])
}
