import { useEffect, useRef, useState, type RefObject } from "react"
import { AlertDialog } from "@base-ui/react/alert-dialog"
import { useAccount } from "@/auth/session"
import { sessionPath, type BackgroundTask } from "./session"
import { isActiveTask, taskLabel } from "./task-activity"

export interface TaskAction { id: string; kind: "stop" | "hide" }

export function TaskActionDialog({ action, task, sessionId, trigger, onClose, onChanged }: {
  action: TaskAction; task: BackgroundTask; sessionId: string; trigger: RefObject<HTMLButtonElement | null>
  onClose: () => void; onChanged: () => Promise<void>
}) {
  const { request } = useAccount()
  const [pending, setPending] = useState(false)
  const [error, setError] = useState("")
  const cancel = useRef<HTMLButtonElement>(null)
  const operation = useRef<AbortController | null>(null)
  const source = useRef(document.activeElement)
  const stop = action.kind === "stop"
  const alreadyFinished = stop && !isActiveTask(task)
  const verb = stop ? "结束任务" : "从任务列表移除"
  useEffect(() => () => operation.current?.abort(), [])

  async function confirm() {
    if (alreadyFinished) { onClose(); return }
    if (operation.current) return
    const controller = new AbortController()
    operation.current = controller
    setError("")
    setPending(true)
    try {
      const path = sessionPath(sessionId) + "/tasks/" + encodeURIComponent(task.id)
      const response = await request(stop ? path : path + "/list-entry", { method: "DELETE", signal: controller.signal })
      if (!response.ok) throw new Error()
      await onChanged()
      if (!controller.signal.aborted) onClose()
    } catch {
      if (!controller.signal.aborted) setError(verb + "失败，请重试。")
    } finally {
      operation.current = null
      if (!controller.signal.aborted) setPending(false)
    }
  }

  return <AlertDialog.Root open onOpenChange={open => { if (!open && !pending) onClose() }}>
    <AlertDialog.Portal>
      <AlertDialog.Backdrop className="modal-backdrop" />
      <AlertDialog.Popup className="modal-card" initialFocus={cancel} finalFocus={() =>
        source.current instanceof HTMLButtonElement && source.current.isConnected && !source.current.disabled
          ? source.current : trigger.current}>
        <AlertDialog.Title>{verb}「{task.description}」？</AlertDialog.Title>
        <AlertDialog.Description>
          {alreadyFinished ? "任务" + taskLabel(task) + "。记录已保留。"
            : stop ? "确认后将停止此任务，并通知 Agent。"
            : "任务将从当前聊天的浮窗移除。你仍可以在聊天记录中查看详情和日志。"}
        </AlertDialog.Description>
        {error && <p role="alert">{error}</p>}
        <div className="modal-actions">
          <button type="button" ref={cancel} disabled={pending} onClick={onClose}>{alreadyFinished ? "关闭" : "取消"}</button>
          {!alreadyFinished && <button type="button" className="confirm-delete" disabled={pending} onClick={confirm}>
            {pending ? "正在处理…" : stop ? "结束任务" : "移除"}
          </button>}
        </div>
      </AlertDialog.Popup>
    </AlertDialog.Portal>
  </AlertDialog.Root>
}
