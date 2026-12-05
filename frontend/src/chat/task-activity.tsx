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

type TaskProps = { task: BackgroundTask; sessionId: string }

export function isActiveTask(task: BackgroundTask) {
  return ["submitting", "queued", "starting", "running"].includes(task.state)
}

export function taskLabel(task: BackgroundTask) {
  return task.state === "failed" && (task.result?.phase === "submit" || (!task.result?.phase && task.admitted == null && !task.queued))
    ? "提交失败" : labels[task.state]
}

export function taskTone(task: BackgroundTask) {
  if (task.state === "failed") return "error"
  if (task.state === "completed") return "success"
  if (task.state === "queued" || task.state === "submitting") return "waiting"
  return isActiveTask(task) ? "active" : "warning"
}

export function TaskDetails({ task, sessionId }: TaskProps) {
  const { request } = useAccount()
  const [entries, setEntries] = useState<LogEntry[]>([])
  const [truncated, setTruncated] = useState(false)
  const [logError, setLogError] = useState(false)
  const [cancelError, setCancelError] = useState(false)
  const [cancelling, setCancelling] = useState(false)
  const last = useRef(0)
  const path = sessionPath(sessionId) + "/tasks/" + encodeURIComponent(task.id)
  const rejected = taskLabel(task) === "提交失败"
  const active = isActiveTask(task)
  useEffect(() => {
    if (rejected) return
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
  }, [path, active, rejected, request])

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

  const result = task.result
  return <div className="command-details task-details">
    <dl className="command-input"><dt className="sr-only">后台命令</dt>
      <dd><span className="command-prompt" aria-hidden="true" /><pre>{task.command}</pre></dd></dl>
    <div className="task-times">
      <span>{time(task.queued_at ?? task.created)} {task.queued ? "排队" : "创建"}</span>
      {task.admitted != null && <span>{time(task.admitted)} 已提交</span>}
      {task.started != null && <span>{time(task.started)} 开始执行</span>}
      {task.notice && <span>{new Date(task.notice.at).toLocaleTimeString()} {taskLabel(task)}</span>}
      {result?.exit_code != null && <span>退出码 {result.exit_code}</span>}
    </div>
    {truncated && <p className="command-truncated">仅显示最近的日志</p>}
    {entries.length > 0 && <pre className="task-log" aria-label="任务日志">{entries.map(entry =>
      <span key={entry.seq} className={entry.stream === "stderr" ? "log-stderr" : undefined}>
        <span className="log-time">{time(entry.at)} {entry.stream} </span>{entry.content}
      </span>)}</pre>}
    {result && <dl className="task-result">
      {(["stdout", "stderr"] as const).map(stream => {
        const content = result[stream]
        if (!content || content === entries.filter(e => e.stream === stream).map(e => e.content).join("")) return null
        return <div key={stream}><dt>{stream === "stdout" ? "标准输出" : "标准错误"}</dt>
          <dd><pre className={stream === "stderr" ? "command-error" : undefined}>{content}</pre></dd></div>
      })}
    </dl>}
    {!entries.length && !result?.stdout && !result?.stderr && !logError && <p className="task-empty-output">暂无输出</p>}
    {result?.truncated && <p className="command-truncated">输出已截断</p>}
    {logError && <p role="status">日志连接中断，正在重连…</p>}
    {active && <div className="task-actions">
      <button type="button" disabled={cancelling || task.cancel_requested} onClick={cancel}>
        {cancelling || task.cancel_requested ? "正在取消…" : "取消任务"}
      </button>
      {cancelError && <span role="alert">取消失败，请重试。</span>}
    </div>}
  </div>
}

export function TaskActivity({ task, sessionId }: TaskProps) {
  const [open, setOpen] = useState(false)
  return (
    <details className="command-activity" onToggle={e => setOpen(e.currentTarget.open)}>
      <summary>
        {task.state === "queued" ? <Clock3 className="command-icon" /> : <SquareTerminal className="command-icon" />}
        <span className="command-preview">{task.description}</span>
        <span className="command-status" data-tone={taskTone(task)}>{taskLabel(task)}</span>
        <ChevronRight className="command-chevron" aria-hidden="true" />
      </summary>
      {open && <TaskDetails sessionId={sessionId} task={task} />}
    </details>
  )
}
