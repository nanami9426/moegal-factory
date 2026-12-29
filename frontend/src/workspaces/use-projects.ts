import { useCallback, useEffect, useRef, useState } from "react"
import { useAccount, type ExecutionEnvironment } from "@/auth/session"

interface Project {
  id: string
  name: string
  execution_environment: ExecutionEnvironment
}

export type ProjectFilter = "all" | ExecutionEnvironment

function normalizeProject(project: Project): Project {
  // 旧版接口的项目均保存在云端。
  return { ...project, execution_environment: project.execution_environment ?? "sandbox" }
}

export function useProjects() {
  const { request, scope } = useAccount()
  const [items, setItems] = useState<Project[]>([])
  // 切换本机和云端聊天会重新挂载侧栏。展开状态跟随各账号的项目列表，编号相同也互不影响。
  const [expanded, setExpanded] = useState(() => new Set<string>())
  const setProjectOpen = useCallback((id: string, open: boolean) => {
    setExpanded(previous => {
      if (previous.has(id) === open) return previous
      const next = new Set(previous)
      if (open) next.add(id)
      else next.delete(id)
      return next
    })
  }, [])
  const [filter, setFilter] = useState<ProjectFilter>("all")
  const [loaded, setLoaded] = useState(false)
  const [removed, setRemoved] = useState(new Set<string>())
  const [error, setError] = useState(false)
  const active = useRef<AbortController | null>(null)
  const pendingCreate = useRef<{ name: string; environment: ExecutionEnvironment; key: string } | null>(null)
  const removals = useRef<BroadcastChannel | null>(null)
  const load = useCallback(async () => {
    active.current?.abort()
    const controller = new AbortController()
    active.current = controller
    try {
      const response = await request("/workspaces", { signal: controller.signal })
      if (!response.ok) throw new Error()
      const rows: Project[] = await response.json()
      if (!controller.signal.aborted) { setItems(rows.map(normalizeProject)); setLoaded(true); setError(false) }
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
    setProjectOpen(id, false)
    setRemoved(previous => new Set(previous).add(id))
    setItems(previous => previous.filter(project => project.id !== id))
    void load()
  }, [load, setProjectOpen])

  useEffect(() => {
    if (typeof BroadcastChannel === "undefined") return
    const channel = new BroadcastChannel("moegal.removed-projects." + scope)
    removals.current = channel
    channel.onmessage = event => { if (typeof event.data === "string") forget(event.data) }
    return () => { channel.close(); removals.current = null }
  }, [forget, scope])

  async function remove(id: string) {
    const response = await request("/workspaces/" + encodeURIComponent(id), { method: "DELETE" })
    if (response.status !== 204 && response.status !== 404) throw new Error("Remove failed")
    forget(id)
    removals.current?.postMessage(id)
  }

  async function create(name: string, environment: ExecutionEnvironment): Promise<string> {
    if (pendingCreate.current?.name !== name || pendingCreate.current.environment !== environment) {
      pendingCreate.current = { name, environment, key: crypto.randomUUID() }
    }
    const response = await request("/workspaces", { method: "POST",
      headers: { "Content-Type": "application/json", "Idempotency-Key": pendingCreate.current.key },
      body: JSON.stringify({ name, execution_environment: environment }) })
    if (!response.ok) {
      const detail = (await response.json().catch(() => null))?.detail
      throw new Error(typeof detail === "string" ? detail : "创建失败，请重试。")
    }
    const item = normalizeProject(await response.json())
    pendingCreate.current = null
    active.current?.abort()
    setFilter(previous => previous === "all" ? previous : item.execution_environment)
    setItems(previous => [item, ...previous.filter(p => p.id !== item.id)])
    void load()
    return item.id
  }
  return { items, expanded, setProjectOpen, filter, setFilter, create, remove, load, loaded, removed, error }
}
