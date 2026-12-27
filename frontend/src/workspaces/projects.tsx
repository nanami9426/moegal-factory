import { useRef, useState, type FormEvent, type RefObject } from "react"
import { Dialog } from "@base-ui/react/dialog"
import { Cloud, Folders, Funnel, MessageCircle, Monitor, Plus } from "lucide-react"
import { fixedLocation, sourceNames, type Source } from "@/api/client"
import { useLibraries } from "@/chat/libraries"
import { executionNames, useConnections, type ExecutionEnvironment } from "@/auth/session"
import { DropdownMenu, DropdownMenuContent, DropdownMenuGroup, DropdownMenuLabel,
  DropdownMenuRadioGroup, DropdownMenuRadioItem, DropdownMenuTrigger } from "../components/ui/dropdown-menu"
import type { ProjectFilter } from "./use-projects"

export function LocationFilterMenu({ target, filter, setFilter }: {
  target: "项目" | "普通聊天"
  filter: ProjectFilter
  setFilter: (filter: ProjectFilter) => void
}) {
  const name = "筛选" + target
  const suffix = target === "项目" ? "项目" : "聊天"
  const filters = [
    { value: "all", label: "全部", icon: target === "项目" ? Folders : MessageCircle },
    { value: "windows", label: sourceNames.local, icon: Monitor },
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

export function CreateProjectDialog({ onCreated, composerRef, defaultEnvironment }: {
  onCreated: (id: string, target: Source) => void
  composerRef: RefObject<HTMLTextAreaElement | null>
  defaultEnvironment?: ExecutionEnvironment
}) {
  const { libraries } = useLibraries()
  const { cloudState, requestLogin } = useConnections()
  const ownerFor = (value?: ExecutionEnvironment) => libraries.find(({ account }) =>
    account.source === "legacy" || fixedLocation[account.source] === value)
  const [open, setOpen] = useState(false)
  const [name, setName] = useState("")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const [choice, setChoice] = useState<ExecutionEnvironment>()
  const environment = choice ?? defaultEnvironment
  const owner = ownerFor(environment)
  const input = useRef<HTMLInputElement>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  const created = useRef(false)

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (busy || !name.trim() || !environment || !owner) return
    setBusy(true)
    setError("")
    try {
      const id = await owner.projects.create(name.trim(), environment)
      created.current = true
      setOpen(false)
      onCreated(id, owner.account.source)
    } catch (reason) {
      setError(reason instanceof Error && !(reason instanceof TypeError) && reason.message ? reason.message : "创建失败，请重试。")
    } finally { setBusy(false) }
  }
  return <Dialog.Root open={open} onOpenChange={next => {
    if (busy) return
    if (next) {
      created.current = false
      setName("")
      // 保留用户筛选的位置。云端失联时必须明确改选本机才能创建。
      setChoice(defaultEnvironment)
      setError("")
    }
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
              const needsLogin = value === "sandbox" && cloudState === "guest"
              return <label key={value}>
                <input type="radio" name="location" value={value} disabled={!ownerFor(value) && !needsLogin} checked={environment === value}
                  onClick={() => { if (needsLogin) requestLogin("project") }}
                  onChange={() => { setChoice(value); setError("") }} />
                <Icon aria-hidden="true" />{executionNames[value]}
              </label>
            })}</div>
            <p>项目文件和命令使用同一位置，创建后无法更改。</p>
            {cloudState === "guest" && environment === "sandbox" && <p role="status">
              登录后才能创建云端项目。<button type="button" className="cloud-sign-in" onClick={() => requestLogin("project")}>登录云端</button>
            </p>}
            {!ownerFor("sandbox") && cloudState !== "guest" && <p>连接并登录云端后可创建云端项目。</p>}
            {!ownerFor("windows") && <p>本地项目只能在本机工作台创建。</p>}
            {environment === "windows" && <p className="project-warning">当前没有沙箱隔离。</p>}
          </fieldset>
          {error && <p role="alert">{error}</p>}
          <div className="modal-actions">
            <Dialog.Close type="button" disabled={busy}>取消</Dialog.Close>
            <button type="submit" className="confirm-create" disabled={busy || !name.trim() || !environment || !owner}>{busy ? "正在创建…" : "创建"}</button>
          </div>
        </form>
      </Dialog.Popup>
    </Dialog.Portal>
  </Dialog.Root>
}
