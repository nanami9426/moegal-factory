import { useRef, useState, type FormEvent, type RefObject } from "react"
import { Dialog } from "@base-ui/react/dialog"
import { ChevronDown, Cloud, Folders, Funnel, MessageCircle, Monitor, Plus } from "lucide-react"
import { executionNames, type ExecutionEnvironment } from "@/auth/session"
import { DropdownMenu, DropdownMenuContent, DropdownMenuGroup, DropdownMenuItem, DropdownMenuLabel,
  DropdownMenuRadioGroup, DropdownMenuRadioItem, DropdownMenuTrigger } from "../components/ui/dropdown-menu"
import { InputGroupButton } from "../components/ui/input-group"
import type { ProjectFilter, useProjects } from "./use-projects"

export function LocationFilterMenu({ target, filter, setFilter }: {
  target: "项目" | "普通聊天"
  filter: ProjectFilter
  setFilter: (filter: ProjectFilter) => void
}) {
  const name = "筛选" + target
  const suffix = target === "项目" ? "项目" : "聊天"
  const filters = [
    { value: "all", label: "全部", icon: target === "项目" ? Folders : MessageCircle },
    { value: "windows", label: "本机", icon: Monitor },
    { value: "sandbox", label: "云端", icon: Cloud },
  ] as const
  const label = filters.find(option => option.value === filter)!.label
  const title = label + suffix
  return <DropdownMenu>
    <DropdownMenuTrigger className="project-filter" data-filtered={filter !== "all"}
      aria-label={name} aria-description={title} title={name + " · " + title}>
      <Funnel aria-hidden="true" />
      {filter !== "all" && <span>{label}</span>}
    </DropdownMenuTrigger>
    <DropdownMenuContent className="model-menu project-filter-menu" aria-label={name} align="start">
      <DropdownMenuRadioGroup value={filter} onValueChange={setFilter}>
        {filters.map(({ value, label, icon: Icon }) =>
          <DropdownMenuRadioItem key={value} value={value} closeOnClick>
            <Icon aria-hidden="true" />{label + suffix}
          </DropdownMenuRadioItem>)}
      </DropdownMenuRadioGroup>
    </DropdownMenuContent>
  </DropdownMenu>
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
      {!selected && <MessageCircle aria-hidden="true" className="ordinary-chat-icon" />}
      <span>{label}</span><ChevronDown aria-hidden="true" />
    </DropdownMenuTrigger>
    <DropdownMenuContent className="model-menu" side="top" sideOffset={6} align="start">
      <DropdownMenuGroup>
        <DropdownMenuLabel>选择项目</DropdownMenuLabel>
        <DropdownMenuRadioGroup value={selected ?? ""} onValueChange={id => onSelect(id || null)}>
          <DropdownMenuRadioItem value="" closeOnClick><MessageCircle aria-hidden="true" />普通聊天</DropdownMenuRadioItem>
          {projects.items.map(p => <DropdownMenuRadioItem key={p.id} value={p.id} closeOnClick
            aria-description={executionNames[p.execution_environment]} title={executionNames[p.execution_environment]}>
            {p.execution_environment === "windows" ? <Monitor aria-hidden="true" /> : <Cloud aria-hidden="true" />}
            {p.name}
          </DropdownMenuRadioItem>)}
        </DropdownMenuRadioGroup>
        {projects.error && <DropdownMenuItem onClick={projects.load}>重新加载项目</DropdownMenuItem>}
      </DropdownMenuGroup>
    </DropdownMenuContent>
  </DropdownMenu>
}

export function CreateProjectDialog({ create, onCreated, composerRef, defaultEnvironment }: {
  create: (name: string, environment: ExecutionEnvironment) => Promise<string>
  onCreated: (id: string) => void
  composerRef: RefObject<HTMLTextAreaElement | null>
  defaultEnvironment?: ExecutionEnvironment
}) {
  const [open, setOpen] = useState(false)
  const [name, setName] = useState("")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const [choice, setChoice] = useState<ExecutionEnvironment>()
  const environment = choice ?? defaultEnvironment
  const input = useRef<HTMLInputElement>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  const created = useRef(false)

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (busy || !name.trim() || !environment) return
    setBusy(true)
    setError("")
    try {
      const id = await create(name.trim(), environment)
      created.current = true
      setOpen(false)
      onCreated(id)
    } catch (reason) {
      setError(reason instanceof Error && !(reason instanceof TypeError) && reason.message ? reason.message : "创建失败，请重试。")
    } finally { setBusy(false) }
  }
  return <Dialog.Root open={open} onOpenChange={next => {
    if (busy) return
    if (next) { created.current = false; setName(""); setChoice(defaultEnvironment); setError("") }
    setOpen(next)
  }}>
    <Dialog.Trigger ref={trigger} className="create-project"><Plus aria-hidden="true" />创建项目</Dialog.Trigger>
    <Dialog.Portal>
      <Dialog.Backdrop className="modal-backdrop" />
      <Dialog.Popup className="modal-card project-dialog" aria-describedby={undefined} initialFocus={input}
        finalFocus={() => created.current ? composerRef.current : trigger.current}>
        <Dialog.Title>创建项目</Dialog.Title>
        <form onSubmit={submit}>
          <label className="project-name">项目名称<input ref={input} required maxLength={80} value={name} disabled={busy}
            onChange={event => setName(event.target.value)} /></label>
          <fieldset className="project-environment" disabled={busy}>
            <legend>项目位置</legend>
            <div>{(["sandbox", "windows"] as const).map(value => {
              const Icon = value === "windows" ? Monitor : Cloud
              return <label key={value}>
                <input type="radio" name="location" value={value} checked={environment === value}
                  onChange={() => { setChoice(value); setError("") }} />
                <Icon aria-hidden="true" />{executionNames[value]}
              </label>
            })}</div>
            <p>项目文件和命令使用同一位置，创建后无法更改。</p>
            {environment === "windows" && <p className="project-warning">当前没有沙箱隔离。</p>}
          </fieldset>
          {error && <p role="alert">{error}</p>}
          <div className="modal-actions">
            <Dialog.Close type="button" disabled={busy}>取消</Dialog.Close>
            <button type="submit" className="confirm-create" disabled={busy || !name.trim() || !environment}>{busy ? "正在创建…" : "创建"}</button>
          </div>
        </form>
      </Dialog.Popup>
    </Dialog.Portal>
  </Dialog.Root>
}
