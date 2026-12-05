import { useEffect, useRef, useState } from "react"
import { ChevronRight, Clock3, SquareTerminal } from "lucide-react"

import { useAccount } from "@/auth/session"
import { sessionPath, type BackgroundTask } from "./session"

const labels = {
  submitting: "等待确认", queued: "正在排队", starting: "已提交", running: "运行中",
  completed: "已完成", failed: "执行失败", timed_out: "已超时", interrupted: "已中断", cancelled: "已取消",
}
interface LogEntry { seq: number; stream: string; content: string; at: number }

function time(seconds: number) {
  return new Date(seconds * 1000).toLocaleTimeString()
}

export function TaskActivity({ task, sessionId }: { task: BackgroundTask; sessionId: string }) {
  const { request } = useAccount()
  const [open, setOpen] = useState(false)
  const [entries, setEntries] = useState<LogEntry[]>([])
  const [truncated, setTruncated] = useState(false)
  const [logError, setLogError] = useState(false)
  const [cancelError, setCancelError] = useState(false)
  const [cancelling, setCancelling] = useState(false)
  const last = useRef(0)
  const path = sessionPath(sessionId) + "/tasks/" + encodeURIComponent(task.id)
  const rejected = task.state === "failed" && task.admitted == null && !task.queued
  const active = ["submitting", "queued", "starting", "running"].includes(task.state)
  useEffect(() => {
    if (!open || rejected) return
    const controller = new AbortController()
    let timer: number | undefined
    async function refresh() {
      let retry = active
      try {
        const response = await request(path + "/logs?after=" + last.current, { signal: controller.signal })
        if (!response.ok) throw new Error()
        const data: { entries: LogEntry[]; truncated: boolean } = await response.json()
        if (controller.signal.aborted) return
        if (data.entries.length) {
          last.current = data.entries.at(-1)!.seq
          setEntries(old => [...old, ...data.entries].slice(-128))
        }
        if (data.truncated || last.current > 128) setTruncated(true)
        setLogError(false)
      } catch {
        if (controller.signal.aborted) return
        setLogError(true)
        retry = true
      }
      if (retry && !controller.signal.aborted) timer = window.setTimeout(refresh, 1500)
    }
    void refresh()
    return () => { controller.abort(); window.clearTimeout(timer) }
  }, [open, path, active, rejected, request])

  async function cancel() {
    setCancelling(true)
    setCancelError(false)
    try {
      if (!(await request(path, { method: "DELETE" })).ok) throw new Error()
    } catch {
      setCancelError(true)
      setCancelling(false)
    }
  }

  const tone = active ? "active" : task.state === "failed" ? "error" : task.state === "completed" ? "muted" : "warning"
  return (
    <details className="command-activity" onToggle={e => setOpen(e.currentTarget.open)}>
      <summary>
        {task.state === "queued" ? <Clock3 className="command-icon" /> : <SquareTerminal className="command-icon" />}
        <span className="command-preview">{task.description}</span>
        <span className="command-status" data-tone={tone}>{rejected ? "提交失败" : labels[task.state]}</span>
        <ChevronRight className="command-chevron" aria-hidden="true" />
      </summary>
      {open && <div className="command-details">
        <dl className="command-input"><dt className="sr-only">后台命令</dt>
          <dd><span className="command-prompt" aria-hidden="true" /><pre>{task.command}</pre></dd></dl>
        <div className="task-times">
          {task.queued && <span>{time(task.created)} 排队</span>}
          {task.admitted && <span>{time(task.admitted)} 已提交</span>}
          {task.started && <span>{time(task.started)} 开始执行</span>}
          {task.result?.exit_code != null && <span>退出码 {task.result.exit_code}</span>}
        </div>
        {truncated && <p className="command-truncated">仅显示最近的日志</p>}
        {entries.length > 0 ? <pre className="task-log" aria-label="任务日志">{entries.map(entry =>
          <span key={entry.seq} className={entry.stream === "stderr" ? "log-stderr" : undefined}>
            <span className="log-time">{time(entry.at)} {entry.stream} </span>{entry.content}
          </span>)}</pre> : task.result && <pre>{[task.result.stdout, task.result.stderr].filter(Boolean).join("\n")}</pre>}
        {!entries.length && task.result?.truncated && <p className="command-truncated">输出已截断</p>}
        {logError && <p role="status">日志连接中断，正在重连…</p>}
        {active && <div className="task-actions">
          <button type="button" disabled={cancelling || task.cancel_requested} onClick={cancel}>
            {cancelling || task.cancel_requested ? "正在取消…" : "取消任务"}
          </button>
          {cancelError && <span role="alert">取消失败，请重试。</span>}
        </div>}
      </div>}
    </details>
  )
}
