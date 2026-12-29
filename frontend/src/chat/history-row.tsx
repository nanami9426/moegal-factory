import { useRef, useState } from "react"
import { AlertDialog } from "@base-ui/react/alert-dialog"
import { Cloud, Monitor, Ellipsis, Pencil, Trash2 } from "lucide-react"
import { Link } from "react-router"

import { sourceNames, type Source } from "@/api/client"
import { copyAction, DesktopMenu, type MenuAction } from "@/components/ui/context-menu"
import type { SessionSummary } from "./session"
import { chatPath } from "./chat-path"
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu"

const shortDate = new Intl.DateTimeFormat("zh-CN", { month: "numeric", day: "numeric" })
const shortTime = new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", hour12: false })

interface HistoryRowProps {
  scope: string
  source: Source
  session: SessionSummary
  active: boolean
  onSelect?: () => void
  onRename?: (id: string, title: string) => Promise<void>
  onDelete: (id: string) => Promise<void>
}

export function HistoryRow({ session, scope, source, active, onSelect, onDelete, onRename }: HistoryRowProps) {
  const [original, setOriginal] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  const [failed, setFailed] = useState(false)
  const finished = useRef(false)
  const renameRequested = useRef(false)
  const [phase, setPhase] = useState<"closed" | "confirm" | "deleting" | "error">("closed")
  const trigger = useRef<HTMLButtonElement>(null)
  const cancel = useRef<HTMLButtonElement>(null)
  const date = new Date(session.updated_at)
  const formatted = (date.toDateString() === new Date().toDateString() ? shortTime : shortDate).format(date)

  function beginRename(): void {
    if (!onRename) return
    finished.current = false
    setFailed(false)
    requestAnimationFrame(() => setOriginal(session.title))
  }

  const requestDelete = () => setPhase("confirm")

  async function confirmDelete() {
    setPhase("deleting")
    try {
      await onDelete(session.session_id)
      setPhase("closed")
    } catch {
      setPhase("error")
    }
  }

  async function finishRename(value: string, cancel = false): Promise<void> {
    // 回车或 Esc 移除输入框时也可能触发失焦，同一次编辑只提交一次。
    if (finished.current) return
    finished.current = true
    const title = value.trim()
    if (cancel || !title || title === original || title === session.title || !onRename) {
      setOriginal(null)
      return
    }
    setSaving(true)
    try {
      await onRename(session.session_id, title)
      setOriginal(null)
    } catch {
      finished.current = false
      setFailed(true)
    } finally {
      setSaving(false)
    }
  }

  if (original !== null) {
    return <div className="history-entry" role="group" aria-label={session.title}>
      <input className="history-row history-rename" aria-label="对话名称" defaultValue={original}
        autoFocus onFocus={event => event.currentTarget.select()} maxLength={80} readOnly={saving}
        onBlur={event => void finishRename(event.currentTarget.value)}
        onKeyDown={event => {
          if (event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) return
          if (event.key !== "Escape" && event.key !== "Enter") return
          event.preventDefault()
          event.stopPropagation()
          void finishRename(event.currentTarget.value, event.key === "Escape")
        }} />
      {failed && !saving && <p className="history-status" role="alert">重命名失败，请按回车重试。</p>}
    </div>
  }

  const items: MenuAction[] = [
    { label: "重命名", icon: Pencil, run: beginRename, disabled: !onRename },
    copyAction("复制对话名称", session.title),
    { label: "删除对话", icon: Trash2, run: requestDelete, danger: true, separatorBefore: true },
  ]
  const row = (
    <div className="history-entry" role="group" aria-label={session.title}>
      <Link to={chatPath(session.workspace_id ?? null, session.session_id)} state={{ accountScope: scope }} replace={active}
        className="history-row"
        title={session.title} aria-label={session.title} aria-current={active ? "page" : undefined}
        aria-description={source !== "legacy" ? sourceNames[source] : undefined}
        onClick={event => { if (!(event.ctrlKey || event.metaKey || event.shiftKey || event.altKey)) onSelect?.() }}>
        {source !== "legacy" && !session.workspace_id && (source === "local"
          ? <Monitor className="history-source" aria-label={sourceNames.local} /> : <Cloud className="history-source" aria-label="云端" />)}
        <span>{session.title}</span><time dateTime={session.updated_at}>{formatted}</time>
      </Link>
      <DropdownMenu onOpenChangeComplete={open => {
        // 等菜单关闭后再替换触发按钮，避免移动端抽屉恢复焦点导致输入框立即失焦。
        if (open || !renameRequested.current) return
        renameRequested.current = false
        beginRename()
      }}>
        <DropdownMenuTrigger ref={trigger} className="history-more" aria-label="对话选项" title="对话选项">
          <Ellipsis aria-hidden="true" />
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end">
          <DropdownMenuItem disabled={!onRename} onClick={() => { renameRequested.current = true }}>
            <Pencil aria-hidden="true" />重命名
          </DropdownMenuItem>
          <DropdownMenuItem variant="destructive" onClick={requestDelete}>
            <Trash2 aria-hidden="true" />删除对话
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
    </div>
  )
  return (
    <>
      <DesktopMenu label="对话操作" items={items}>{row}</DesktopMenu>
      {phase !== "closed" && (
        <AlertDialog.Root open onOpenChange={open => { if (!open && phase !== "deleting") setPhase("closed") }}>
          <AlertDialog.Portal>
            <AlertDialog.Backdrop className="modal-backdrop" />
            <AlertDialog.Popup className="modal-card" initialFocus={cancel} finalFocus={trigger}>
              <AlertDialog.Title>删除对话？</AlertDialog.Title>
              <AlertDialog.Description>
                {session.workspace_id
                  ? `将永久删除「${session.title}」。项目文件、上传原件和项目记忆会保留。`
                  : `将永久删除「${session.title}」及这段对话在${source === "legacy" ? "本机和云端" : sourceNames[source]}的文件，包括上传原件。`}
              </AlertDialog.Description>
              {phase === "error" && <p role="alert">删除失败，请重试。</p>}
              <div className="modal-actions">
                <button type="button" ref={cancel} disabled={phase === "deleting"} onClick={() => setPhase("closed")}>取消</button>
                <button type="button" className="confirm-delete" disabled={phase === "deleting"} onClick={confirmDelete}>
                  {phase === "deleting" ? "正在删除…" : "删除"}
                </button>
              </div>
            </AlertDialog.Popup>
          </AlertDialog.Portal>
        </AlertDialog.Root>
      )}
    </>
  )
}
