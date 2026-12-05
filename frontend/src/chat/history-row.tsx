import { useRef, useState } from "react"
import { AlertDialog } from "@base-ui/react/alert-dialog"
import { Ellipsis, Trash2 } from "lucide-react"
import { Link } from "react-router"

import type { SessionSummary } from "./session"
import { chatPath } from "./chat-path"
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu"

const shortDate = new Intl.DateTimeFormat("zh-CN", { month: "numeric", day: "numeric" })
const shortTime = new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", hour12: false })

interface HistoryRowProps {
  session: SessionSummary
  active: boolean
  onSelect?: () => void
  onDelete: (id: string) => Promise<void>
}

export function HistoryRow({ session, active, onSelect, onDelete }: HistoryRowProps) {
  const [phase, setPhase] = useState<"closed" | "confirm" | "deleting" | "error">("closed")
  const trigger = useRef<HTMLButtonElement>(null)
  const cancel = useRef<HTMLButtonElement>(null)
  const date = new Date(session.updated_at)
  const formatted = (date.toDateString() === new Date().toDateString() ? shortTime : shortDate).format(date)

  async function confirmDelete() {
    setPhase("deleting")
    try {
      await onDelete(session.session_id)
      setPhase("closed")
    } catch {
      setPhase("error")
    }
  }

  return (
    <div className="history-entry" role="group" aria-label={session.title}>
      <Link to={chatPath(session.workspace_id ?? null, session.session_id)} className="history-row"
        title={session.title} aria-label={session.title} aria-current={active ? "page" : undefined}
        onClick={event => { if (!(event.ctrlKey || event.metaKey || event.shiftKey || event.altKey)) onSelect?.() }}>
        <span>{session.title}</span><time dateTime={session.updated_at}>{formatted}</time>
      </Link>
      <DropdownMenu>
        <DropdownMenuTrigger ref={trigger} className="history-more" aria-label="对话选项" title="对话选项">
          <Ellipsis aria-hidden="true" />
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end">
          <DropdownMenuItem variant="destructive" onClick={() => setPhase("confirm")}>
            <Trash2 aria-hidden="true" />删除对话
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
      {phase !== "closed" && (
        <AlertDialog.Root open onOpenChange={open => { if (!open && phase !== "deleting") setPhase("closed") }}>
          <AlertDialog.Portal>
            <AlertDialog.Backdrop className="modal-backdrop" />
            <AlertDialog.Popup className="modal-card" initialFocus={cancel} finalFocus={trigger}>
              <AlertDialog.Title>删除对话？</AlertDialog.Title>
              <AlertDialog.Description>「{session.title}」及其中的消息会被永久删除。</AlertDialog.Description>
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
    </div>
  )
}
