import { useCallback, useEffect, useRef, useState } from "react"
import { useAccount } from "@/auth/session"

interface Project { id: string; name: string }

export function useProjects() {
  const { request, user } = useAccount()
  const [items, setItems] = useState<Project[]>([])
  const [loaded, setLoaded] = useState(false)
  const [removed, setRemoved] = useState(new Set<string>())
  const [error, setError] = useState(false)
  const active = useRef<AbortController | null>(null)
  const pendingCreate = useRef<{ name: string; key: string } | null>(null)
  const removals = useRef<BroadcastChannel | null>(null)
  const load = useCallback(async () => {
    active.current?.abort()
    const controller = new AbortController()
    active.current = controller
    try {
      const response = await request("/workspaces", { signal: controller.signal })
      if (!response.ok) throw new Error()
      const rows: Project[] = await response.json()
      if (!controller.signal.aborted) { setItems(rows); setLoaded(true); setError(false) }
    } catch {
      if (!controller.signal.aborted) setError(true)
    }
  }, [request])

  useEffect(() => {
    void load()
    window.addEventListener("focus", load)
    return () => { active.current?.abort(); window.removeEventListener("focus", load) }
  }, [load])

  const forget = useCallback((id: string) => {
    active.current?.abort()
    setRemoved(previous => new Set(previous).add(id))
    setItems(previous => previous.filter(project => project.id !== id))
    void load()
  }, [load])

  useEffect(() => {
    if (typeof BroadcastChannel === "undefined") return
    const channel = new BroadcastChannel("moegal.removed-projects." + user.id)
    removals.current = channel
    channel.onmessage = event => { if (typeof event.data === "string") forget(event.data) }
    return () => { channel.close(); removals.current = null }
  }, [forget, user.id])

  async function remove(id: string) {
    const response = await request("/workspaces/" + encodeURIComponent(id), { method: "DELETE" })
    if (response.status !== 204 && response.status !== 404) throw new Error("Remove failed")
    forget(id)
    removals.current?.postMessage(id)
  }

  async function create(name: string) {
    if (pendingCreate.current?.name !== name) pendingCreate.current = { name, key: crypto.randomUUID() }
    const response = await request("/workspaces", { method: "POST",
      headers: { "Content-Type": "application/json", "Idempotency-Key": pendingCreate.current.key },
      body: JSON.stringify({ name }) })
    if (!response.ok) throw new Error()
    const item: Project = await response.json()
    pendingCreate.current = null
    active.current?.abort()
    setItems(previous => [item, ...previous.filter(p => p.id !== item.id)])
    void load()
    return item.id
  }
  return { items, create, remove, load, loaded, removed, error }
}
