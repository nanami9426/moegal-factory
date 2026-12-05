import { useLayoutEffect, useRef, useState, type RefObject } from "react"
import { PanelRightClose } from "lucide-react"
import type { BackgroundTask } from "./session"
import { isActiveTask, TaskDetails, taskLabel, taskTone } from "./task-activity"

const widthKey = "moegal.task-sidebar.width"

function savedWidth() {
  try {
    const value = Number(sessionStorage.getItem(widthKey))
    if (Number.isFinite(value) && value > 0) return value
  } catch { /* Storage may be unavailable. */ }
  return 400
}

export function TaskSidebar({ task, sessionId, sidebar, onClose, onStop }: {
  task: BackgroundTask; sessionId: string; sidebar: RefObject<HTMLElement | null>; onClose: () => void; onStop: () => void
}) {
  const [preferred, setPreferred] = useState(savedWidth)
  const [available, setAvailable] = useState(0)
  const drag = useRef<{ pointer: number; startX: number; startWidth: number } | null>(null)
  useLayoutEffect(() => {
    const area = sidebar.current!.parentElement!
    const measure = () => setAvailable(area.clientWidth)
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(area)
    return () => observer.disconnect()
  }, [sidebar])
  useLayoutEffect(() => { sidebar.current?.focus({ preventScroll: true }) }, [sidebar, task.id])
  const overlay = available < 720
  const min = Math.min(280, available)
  const max = overlay ? available : available - 360
  const clamp = (w: number) => Math.min(max, Math.max(min, Math.round(w)))
  const width = clamp(preferred)

  function remember(value: number) {
    const next = clamp(value)
    setPreferred(next)
    try { sessionStorage.setItem(widthKey, String(next)) } catch { /* The in-memory preference still applies. */ }
  }

  return <aside className="task-sidebar" data-overlay={overlay} style={{ width }} aria-label="任务详情"
    tabIndex={-1} ref={sidebar} onKeyDown={event => {
      if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); onClose() }
    }}>
    <div className="task-resizer" role="separator" tabIndex={0} aria-label="调整任务侧栏宽度" title="拖动调整侧栏宽度"
      aria-orientation="vertical" aria-valuemin={min} aria-valuemax={max} aria-valuenow={width}
      aria-valuetext={width + " 像素"}
      onPointerDown={event => {
        if (event.button !== 0 || drag.current) return
        drag.current = { pointer: event.pointerId, startX: event.clientX, startWidth: width }
        event.currentTarget.setPointerCapture(event.pointerId)
      }}
      onPointerMove={event => {
        const start = drag.current
        if (start?.pointer === event.pointerId) setPreferred(clamp(start.startWidth + start.startX - event.clientX))
      }}
      onPointerUp={event => {
        const start = drag.current
        if (start?.pointer !== event.pointerId) return
        remember(start.startWidth + start.startX - event.clientX)
        event.currentTarget.releasePointerCapture(event.pointerId)
      }}
      onLostPointerCapture={() => { drag.current = null }}
      onKeyDown={event => {
        const values: Record<string, number> = { ArrowLeft: width + 16, ArrowRight: width - 16, Home: min, End: max }
        if (Object.hasOwn(values, event.key)) { event.preventDefault(); remember(values[event.key]) }
      }} />
    <header className="task-sidebar-header"><h2>任务详情</h2>
      <button type="button" className="rail-icon" aria-label="关闭任务侧栏" title="关闭任务侧栏" onClick={onClose}><PanelRightClose /></button>
    </header>
    <div className="task-sidebar-body">
      <div className="task-detail-name"><h3>{task.description}</h3>
        <span className="task-state-pill" data-tone={taskTone(task)}>{taskLabel(task)}</span>
      </div>
      <TaskDetails key={task.id} task={task} sessionId={sessionId} />
      {isActiveTask(task) && <button type="button" className="task-stop" disabled={task.cancel_requested} onClick={onStop}>
        {task.cancel_requested ? "正在结束…" : "结束任务"}
      </button>}
    </div>
  </aside>
}
