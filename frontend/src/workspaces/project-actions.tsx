import { useRef, useState, type ReactNode } from "react"
import { AlertDialog } from "@base-ui/react/alert-dialog"
import { Ellipsis, FolderOpen, SquarePen, Trash2 } from "lucide-react"
import { copyAction, DesktopMenu, type MenuAction } from "@/components/ui/context-menu"
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "../components/ui/dropdown-menu"

interface ProjectActionsProps {
  children: ReactNode
  name: string
  native: MenuAction[]
  onNew: () => void
  onFiles: () => void
  onRemove: () => Promise<void>
}

export function ProjectActions({ children, name, native, onNew, onFiles, onRemove }: ProjectActionsProps) {
  const [phase, setPhase] = useState<"closed" | "confirm" | "removing" | "error">("closed")
  const more = useRef<HTMLButtonElement>(null)
  const cancel = useRef<HTMLButtonElement>(null)

  async function remove() {
    setPhase("removing")
    try {
      await onRemove()
      setPhase("closed")
    } catch {
      setPhase("error")
    }
  }

  const requestRemoval = () => setPhase("confirm")
  const items: MenuAction[] = [
    { label: "在此项目中新建对话", icon: SquarePen, run: onNew },
    { label: "查看项目文件", icon: FolderOpen, run: onFiles },
    ...native,
    copyAction("复制项目名称", name),
    { label: "移除项目", icon: Trash2, run: requestRemoval, danger: true, separatorBefore: true },
  ]
  return <>
    <DesktopMenu label="项目操作" items={items}>
      <div className="project-row">
        {children}
        <DropdownMenu>
          <DropdownMenuTrigger ref={more} className="rail-icon project-action" aria-label={`「${name}」的更多选项`} title="更多">
            <Ellipsis aria-hidden="true" />
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end">
            <DropdownMenuItem variant="destructive" onClick={requestRemoval}><Trash2 aria-hidden="true" />移除项目</DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
        <button type="button" className="rail-icon project-action" aria-label={`在「${name}」中新建聊天`}
          title="在此项目中新建聊天" onClick={onNew}><SquarePen aria-hidden="true" /></button>
      </div>
    </DesktopMenu>
    {phase !== "closed" && <AlertDialog.Root open onOpenChange={open => {
      if (!open && phase !== "removing") setPhase("closed")
    }}>
      <AlertDialog.Portal>
        <AlertDialog.Backdrop className="modal-backdrop" />
        <AlertDialog.Popup className="modal-card" initialFocus={cancel} finalFocus={more}>
          <AlertDialog.Title>移除项目？</AlertDialog.Title>
          <AlertDialog.Description>「{name}」及其所有聊天和工作区文件将被永久删除，无法恢复。</AlertDialog.Description>
          {phase === "error" && <p role="alert">移除失败，请重试。</p>}
          <div className="modal-actions">
            <button type="button" ref={cancel} disabled={phase === "removing"} onClick={() => setPhase("closed")}>取消</button>
            <button type="button" className="confirm-delete" disabled={phase === "removing"} onClick={remove}>
              {phase === "removing" ? "正在删除…" : "永久删除"}</button>
          </div>
        </AlertDialog.Popup>
      </AlertDialog.Portal>
    </AlertDialog.Root>}
  </>
}
