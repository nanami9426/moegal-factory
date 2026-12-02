import { useCallback, useEffect, useRef, useState, type FormEvent } from "react"
import { FolderPlus } from "lucide-react"
import { useAccount } from "../auth/session"

interface Project { id: string; name: string }

export function useProjects() {
  const { request } = useAccount()
  const [items, setItems] = useState<Project[]>([])
  const [error, setError] = useState(false)
  const active = useRef<AbortController | null>(null)
  const load = useCallback(async () => {
    active.current?.abort()
    const controller = new AbortController()
    active.current = controller
    try {
      const response = await request("/workspaces", { signal: controller.signal })
      if (!response.ok) throw new Error()
      const rows: Project[] = await response.json()
      if (!controller.signal.aborted) { setItems(rows); setError(false) }
    } catch {
      if (!controller.signal.aborted) setError(true)
    }
  }, [request])

  useEffect(() => {
    void load()
    window.addEventListener("focus", load)
    return () => { active.current?.abort(); window.removeEventListener("focus", load) }
  }, [load])

  async function create(name: string) {
    const response = await request("/workspaces", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }) })
    if (!response.ok) throw new Error()
    const item: Project = await response.json()
    active.current?.abort()
    setItems(previous => [item, ...previous.filter(p => p.id !== item.id)])
    void load()
    return item.id
  }
  return { items, create, load, error }
}

export function ProjectPicker({ projects, selected, onSelect }: {
  projects: ReturnType<typeof useProjects>
  selected: string | null
  onSelect: (id: string | null) => void
}) {
  const [editing, setEditing] = useState(false)
  const [name, setName] = useState("")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  async function submit(event: FormEvent) {
    event.preventDefault()
    if (busy || !name.trim()) return
    setBusy(true)
    setError("")
    try {
      onSelect(await projects.create(name.trim()))
      setEditing(false)
      setName("")
    } catch { setError("创建失败，请重试。") } finally { setBusy(false) }
  }
  return <div className="project-picker">
    <div className="project-select">
      <select aria-label="当前项目" value={selected ?? ""} onChange={e => onSelect(e.target.value || null)}>
        <option value="">普通聊天</option>
        {selected && !projects.items.some(p => p.id === selected) && <option value={selected}>当前项目</option>}
        {projects.items.map(p => <option key={p.id} value={p.id}>{p.name}</option>)}
      </select>
      <button type="button" className="rail-icon" title="创建项目" aria-label="创建项目" aria-expanded={editing}
        onClick={() => { setEditing(!editing); setError("") }}><FolderPlus size={18} /></button>
    </div>
    {projects.error && <div>项目加载失败 <button type="button" onClick={projects.load}>重试</button></div>}
    {editing && <form onSubmit={submit}><input autoFocus aria-label="项目名称" placeholder="项目名称" maxLength={80}
      value={name} onChange={e => setName(e.target.value)} /><button disabled={busy || !name.trim()}>创建</button></form>}
    {error && <p role="alert">{error}</p>}
  </div>
}
