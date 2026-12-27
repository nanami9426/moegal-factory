import { useEffect, useRef, useState } from "react"
import { Ban, ChevronRight, CircleAlert, CircleCheck, CircleDashed, CircleStop, Clock3, LoaderCircle, TimerOff } from "lucide-react"

import { executionNames, useAccount } from "@/auth/session"
import { sessionPath, type BackgroundTask } from "./session"
import { TaskResult } from "./task-result"

export const labels = {
  submitting: "等待确认", queued: "正在排队", starting: "已提交", running: "运行中",
  completed: "已完成", failed: "执行失败", timed_out: "已超时", interrupted: "已中断", cancelled: "已取消",
}
interface LogEntry { seq: number; stream: string; content: string }

const clock = new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" })

type TaskProps = { task: BackgroundTask; sessionId: string }

export function isActiveTask(task: Pick<BackgroundTask, "state">) {
  return ["submitting", "queued", "starting", "running"].includes(task.state)
}

function isShellTask(task: BackgroundTask): boolean {
  // 旧会话没有任务类型，当时所有后台任务都在沙箱执行命令。
  return task.kind == null || task.kind === "shell" || task.kind === "windows.shell"
}

export function taskLabel(task: BackgroundTask) {
  if (task.state === "cancelled") {
    if (task.ended_by === "agent") return "已由鸽酱结束"
    if (task.ended_by === "user" || task.ended_by_user) return "已由你结束"
  }
  if (task.cancel_requested && isActiveTask(task)) return "正在结束"
  if (task.state === "running" && task.progress != null) return "运行中 " + task.progress + "%"
  if (task.state === "failed" && !isShellTask(task) && task.result?.error_type === "delivery") return "交付失败"
  return task.state === "failed" && (task.result?.phase === "submit" ||
    (isShellTask(task) && !task.result?.phase && task.admitted == null && !task.queued))
    ? "提交失败" : labels[task.state]
}

export function stageLabel(task: BackgroundTask): string {
  const stage = task.stage
  return stage ? stage.name + " · " + stage.completed + "/" + stage.total : ""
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

  const shell = isShellTask(task)
  const mcp = task.kind?.match(/^mcp\.([\w-]+)\.([\w-]+)$/)
  const result = shell ? task.result : null
  // Log entries are ordered pipe reads; a newline can arrive in the next read.
  const output = entries.map(entry => entry.content).join("")
  const savedStreams = ["stdout", "stderr"].flatMap(stream => {
    const saved = result?.[stream]
    if (typeof saved !== "string" || !saved) return []
    const logged = entries.filter(entry => entry.stream === stream).map(entry => entry.content).join("")
    return logged.includes(saved) ? [] : [{ stream, saved }]
  })
  return <div className="task-details">
    <p className="task-environment">执行环境 · {executionNames[task.execution_environment ?? "sandbox"]}</p>
    {active && (task.stage || task.progress != null) && <div className="task-stage">
      {stageLabel(task)}
      {task.progress != null && <progress aria-label="任务进度" value={task.progress} max={100} />}
    </div>}
    <section>
      <h4>{shell ? "命令" : mcp ? "MCP 工具" : "任务类型"}</h4>
      <pre className="task-command">{shell ? task.command : mcp ? mcp[1] + " / " + mcp[2] : task.kind}</pre>
    </section>
    <section className="task-history">
      <h4>执行记录</h4>
      <ul className="task-times" aria-label="执行记录">
        <li><time>{clock.format(task.created * 1000)}</time> 创建</li>
        {task.queued && <li>{task.queued_at != null && <time>{clock.format(task.queued_at * 1000)}</time>} 排队</li>}
        {task.admitted != null && <li><time>{clock.format(task.admitted * 1000)}</time> 已提交</li>}
        {task.started != null && <li><time>{clock.format(task.started * 1000)}</time> 开始执行</li>}
        {!active && <li>{task.notice && <time>{clock.format(new Date(task.notice.at))}</time>} {taskLabel(task)}</li>}
        {typeof result?.exit_code === "number" && <li>退出码 {result.exit_code}</li>}
      </ul>
    </section>
    {!shell && <TaskResult task={task} />}
    {(shell || active || output || truncated || logError) && <section>
      <h4>{shell ? "原始输出" : "日志"}</h4>
      {output && <pre className="task-log" aria-label="任务日志">{output}</pre>}
      {savedStreams.map(({ stream, saved }) => <div key={stream}>
        {(output.length > 0 || savedStreams.length > 1) &&
          <p className="task-output-note">{stream === "stdout" ? "保存的标准输出" : "保存的标准错误"}</p>}
        <pre className="task-log" aria-label={stream === "stdout" ? "标准输出" : "标准错误"}>{saved}</pre>
      </div>)}
      {!output && !savedStreams.length && !logError && <p className="task-output-note">暂无输出</p>}
      {truncated && <p className="task-output-note">仅显示最近的日志</p>}
      {result?.truncated === true && <p className="task-output-note">输出已截断</p>}
      {logError && <p className="task-output-note" role="status">日志连接中断，正在重连…</p>}
    </section>}
  </div>
}

export function TaskActivity({ task, onShow }: { task: BackgroundTask; onShow: (id: string) => void }) {
  const Icon = task.cancel_requested && isActiveTask(task) ? CircleStop : taskIcons[task.state]
  return <>
    <button type="button" className="task-activity-link" data-tone={taskTone(task)} onClick={() => onShow(task.id)}>
      <Icon className={Icon === LoaderCircle ? "command-icon spinner" : "command-icon"} aria-hidden="true" />
      <span className="command-preview">{task.description}</span>
      <span className="command-status">{taskLabel(task)}</span>
      <ChevronRight className="command-chevron" aria-hidden="true" />
    </button>
    {task.stage && isActiveTask(task) && <p className="task-stage">{stageLabel(task)}</p>}
    {!isShellTask(task) && <TaskResult task={task} compact />}
  </>
}

const taskIcons = {
  submitting: Clock3, queued: Clock3, starting: CircleDashed, running: LoaderCircle,
  completed: CircleCheck, failed: CircleAlert, timed_out: TimerOff, interrupted: CircleStop, cancelled: Ban,
} satisfies Record<BackgroundTask["state"], typeof Clock3>
