import { useRef, useState, type FormEvent, type RefObject } from "react"
import { Dialog } from "@base-ui/react/dialog"
import { ChevronDown, MessageCircle, Plus } from "lucide-react"
import { DropdownMenu, DropdownMenuContent, DropdownMenuGroup, DropdownMenuItem, DropdownMenuLabel,
  DropdownMenuRadioGroup, DropdownMenuRadioItem, DropdownMenuTrigger } from "../components/ui/dropdown-menu"
import { InputGroupButton } from "../components/ui/input-group"
import type { useProjects } from "./use-projects"

export function ProjectPicker({ projects, selected, onSelect }: {
  projects: ReturnType<typeof useProjects>
  selected: string | null
  onSelect: (id: string | null) => void
}) {
  const label = selected ? projects.items.find(p => p.id === selected)?.name ?? "当前项目" : "普通聊天"
  return <DropdownMenu>
    <DropdownMenuTrigger aria-label={`选择项目，当前为 ${label}`} title={label}
      render={<InputGroupButton size="sm" className="composer-picker project-choice" />}>
      {!selected && <MessageCircle aria-hidden="true" className="ordinary-chat-icon" />}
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
