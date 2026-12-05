import { AlertDialog } from "@base-ui/react/alert-dialog"
import { X } from "lucide-react"
import { useEffect, useRef, useState, type RefObject } from "react"
import { createPortal } from "react-dom"
import type { StopReceipt } from "./session"

export function StopChatDialog({ onStop, onClose, onResult, input }: {
  onStop: (operation: string) => Promise<StopReceipt>
  onClose: () => void
  onResult: (receipt: StopReceipt) => void
  input: RefObject<HTMLTextAreaElement | null>
}) {
  const [operation] = useState(() => crypto.randomUUID())
  const [pending, setPending] = useState(false)
  const [error, setError] = useState("")
  const cancel = useRef<HTMLButtonElement>(null)
  const mounted = useRef(false)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  async function confirm() {
    setPending(true)
    setError("")
    try {
      const result = await onStop(operation)
      if (mounted.current) onResult(result)
    } catch {
      setError("暂时无法确认中止结果，请重试。")
      setPending(false)
    }
  }
  return <AlertDialog.Root open onOpenChange={open => { if (!open && !pending) onClose() }}>
    <AlertDialog.Portal>
      <AlertDialog.Backdrop className="modal-backdrop" />
      <AlertDialog.Popup className="modal-card" initialFocus={cancel} finalFocus={input}>
        <AlertDialog.Title>中止当前聊天？</AlertDialog.Title>
        <AlertDialog.Description>将停止当前回复、前台命令和后台任务，并清空这个聊天的待发送消息。</AlertDialog.Description>
        {error && <p role="alert">{error}</p>}
        <div className="modal-actions">
          <button ref={cancel} type="button" disabled={pending} onClick={onClose}>取消</button>
          <button type="button" className="confirm-delete" disabled={pending} onClick={confirm}>
            {pending ? "正在确认…" : "确认中止"}
          </button>
        </div>
      </AlertDialog.Popup>
    </AlertDialog.Portal>
  </AlertDialog.Root>
}

const results = { stopped: "已中止当前聊天的工作。", finished: "任务已正常结束。", queue_cleared: "已清空待发送消息。" }

export function StopToast({ outcome, onClose }: { outcome: keyof typeof results; onClose: () => void }) {
  const [hover, setHover] = useState(false)
  const [focus, setFocus] = useState(false)
  const remaining = useRef(1000)
  useEffect(() => {
    if (hover || focus) return
    const started = performance.now()
    const timer = window.setTimeout(onClose, remaining.current)
    return () => {
      clearTimeout(timer)
      // 悬停或聚焦只暂停倒计时，离开时继续使用剩余时间。
      remaining.current = Math.max(0, remaining.current - (performance.now() - started))
    }
  }, [hover, focus, onClose])
  return createPortal(<div className="stop-toast" onMouseEnter={() => setHover(true)} onMouseLeave={() => setHover(false)}
    onFocus={() => setFocus(true)} onBlur={() => setFocus(false)}>
    <span role="status">{results[outcome]}</span>
    <button type="button" aria-label="关闭提示" onClick={onClose}><X size={16} /></button>
  </div>, document.body)
}
