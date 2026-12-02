import { useCallback, useEffect, useRef, useState, type FormEvent, type RefObject } from "react"
import { Dialog } from "@base-ui/react/dialog"
import { ChevronDown, Plus } from "lucide-react"
import { DropdownMenu, DropdownMenuContent, DropdownMenuGroup, DropdownMenuItem, DropdownMenuLabel,
  DropdownMenuRadioGroup, DropdownMenuRadioItem, DropdownMenuTrigger } from "../components/ui/dropdown-menu"
import { InputGroupButton } from "../components/ui/input-group"
import { useAccount } from "../auth/session"

interface Project { id: string; name: string }

export function useProjects() {
  const { request, user } = useAccount()
  const [items, setItems] = useState<Project[]>([])
  const [loaded, setLoaded] = useState(false)
  const [removed, setRemoved] = useState(new Set<string>())
  const [error, setError] = useState(false)
  const active = useRef<AbortController | null>(null)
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
    const response = await request("/workspaces", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }) })
    if (!response.ok) throw new Error()
    const item: Project = await response.json()
    active.current?.abort()
    setItems(previous => [item, ...previous.filter(p => p.id !== item.id)])
    void load()
    return item.id
  }
  return { items, create, remove, load, loaded, removed, error }
}

export function ProjectPicker({ projects, selected, onSelect }: {
  projects: ReturnType<typeof useProjects>
  selected: string | null
  onSelect: (id: string | null) => void
}) {
  const label = selected ? projects.items.find(p => p.id === selected)?.name ?? "当前项目" : "普通聊天"
  return <DropdownMenu>
    <DropdownMenuTrigger aria-label={`选择项目，当前为 ${label}`} title={label}
      render={<InputGroupButton size="sm" className="composer-picker project-choice" />}>
      <span>{label}</span><ChevronDown aria-hidden="true" />
    </DropdownMenuTrigger>
    <DropdownMenuContent className="model-menu" side="top" sideOffset={6} align="start">
      <DropdownMenuGroup>
        <DropdownMenuLabel>选择项目</DropdownMenuLabel>
        <DropdownMenuRadioGroup value={selected ?? ""} onValueChange={id => onSelect(id || null)}>
          <DropdownMenuRadioItem value="" closeOnClick>普通聊天</DropdownMenuRadioItem>
          {projects.items.map(p => <DropdownMenuRadioItem key={p.id} value={p.id} closeOnClick>{p.name}</DropdownMenuRadioItem>)}
        </DropdownMenuRadioGroup>
        {projects.error && <DropdownMenuItem onClick={projects.load}>重新加载项目</DropdownMenuItem>}
      </DropdownMenuGroup>
    </DropdownMenuContent>
  </DropdownMenu>
}

export function CreateProjectDialog({ create, onCreated, composerRef }: {
  create: (name: string) => Promise<string>
  onCreated: (id: string) => void
  composerRef: RefObject<HTMLTextAreaElement | null>
}) {
  const [open, setOpen] = useState(false)
  const [name, setName] = useState("")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const input = useRef<HTMLInputElement>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  const created = useRef(false)

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (busy || !name.trim()) return
    setBusy(true)
    setError("")
    try {
      const id = await create(name.trim())
      created.current = true
      setOpen(false)
      onCreated(id)
    } catch { setError("创建失败，请重试。") } finally { setBusy(false) }
  }
  return <Dialog.Root open={open} onOpenChange={next => {
    if (busy) return
    if (next) { created.current = false; setName(""); setError("") }
    setOpen(next)
  }}>
    <Dialog.Trigger ref={trigger} className="create-project"><Plus aria-hidden="true" />创建项目</Dialog.Trigger>
    <Dialog.Portal>
      <Dialog.Backdrop className="modal-backdrop" />
      <Dialog.Popup className="modal-card project-dialog" aria-describedby={undefined} initialFocus={input}
        finalFocus={() => created.current ? composerRef.current : trigger.current}>
        <Dialog.Title>创建项目</Dialog.Title>
        <form onSubmit={submit}>
          <label>项目名称<input ref={input} required maxLength={80} value={name} disabled={busy}
            onChange={event => setName(event.target.value)} /></label>
          {error && <p role="alert">{error}</p>}
          <div className="modal-actions">
            <Dialog.Close type="button" disabled={busy}>取消</Dialog.Close>
            <button type="submit" className="confirm-create" disabled={busy || !name.trim()}>{busy ? "正在创建…" : "创建"}</button>
          </div>
        </form>
      </Dialog.Popup>
    </Dialog.Portal>
  </Dialog.Root>
}
