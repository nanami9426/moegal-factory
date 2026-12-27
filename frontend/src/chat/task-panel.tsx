import { useEffect, useId, useRef, useState, type RefObject } from "react"
import { Popover } from "@base-ui/react/popover"
import { ChevronDown, ChevronRight, Cloud, ListChecks, Monitor, X } from "lucide-react"

import { executionNames, useAccount } from "@/auth/session"
import { TaskIndex } from "./task-index"
import type { BackgroundTask } from "./session"
import { isActiveTask, stageLabel, taskTone } from "./task-activity"
import type { TaskAction } from "./task-action-dialog"
import "./tasks.css"

interface TaskListActions {
  onSelect: (id: string) => void
  onAction: (action: TaskAction) => void
}

function TaskRows({ tasks, onSelect, onAction }: TaskListActions & { tasks: BackgroundTask[] }) {
  return <ul className="task-rows">{tasks.map(task => {
    const active = isActiveTask(task)
    const stopping = active && task.cancel_requested
    const label = stopping ? "正在结束" : active ? "结束任务" : "从列表移除"
    const EnvironmentIcon = task.execution_environment === "windows" ? Monitor : Cloud
    return <li key={task.id}>
      <button type="button" className="task-row-open" onClick={() => onSelect(task.id)}>
        <span className="task-dot" data-tone={taskTone(task)} aria-hidden="true" />
        <span className="task-name">{task.description}
          {active && task.stage && <small className="task-stage">{stageLabel(task)}</small>}
        </span>
        {active && task.progress != null && <span className="task-percent">{task.progress}%</span>}
        <span className="task-location" title={executionNames[task.execution_environment ?? "sandbox"]} aria-hidden="true">
          <EnvironmentIcon />
        </span>
      </button>
      <button type="button" className="task-row-action" aria-label={label + "「" + task.description + "」"} title={label}
        disabled={stopping} onClick={() => onAction({ id: task.id, kind: active ? "stop" : "hide" })}>
        <X aria-hidden="true" />
      </button>
    </li>
  })}</ul>
}

export function TaskPanel({ tasks, loaded, onSelect, onAction, confirming, trigger, hasSession }: TaskListActions & {
  hasSession: boolean
  tasks: BackgroundTask[]; loaded: boolean; confirming: boolean; trigger: RefObject<HTMLButtonElement | null>
}) {
  const triggerId = useId()
  const { source } = useAccount()
  const [overview, setOverview] = useState(!hasSession)
  const title = hasSession ? "当前聊天任务" : "全部聊天任务"
  const [open, setOpen] = useState(false)
  const [showFinished, setShowFinished] = useState(false)
  const seen = useRef<Set<string> | null>(null)
  const autoOpened = useRef(false)
  const openingDetails = useRef(false)
  const active = tasks.filter(isActiveTask)
  const running = active.filter(t => t.state !== "queued")
  const queued = active.filter(t => t.state === "queued").sort((a, b) => (a.queued_at ?? a.created) - (b.queued_at ?? b.created))
  const finished = tasks.filter(t => !isActiveTask(t) && !t.list_hidden).sort((a, b) =>
    (b.notice ? Date.parse(b.notice.at) : b.created * 1000) - (a.notice ? Date.parse(a.notice.at) : a.created * 1000))

  useEffect(() => {
    if (!loaded || (confirming && !open)) return
    const ids = tasks.filter(t => !t.list_hidden).map(t => t.id)
    if (seen.current && ids.some(id => !seen.current!.has(id)) && !open) {
      setOverview(false)
      autoOpened.current = true
      openingDetails.current = false
      setOpen(true)
    }
    if (!seen.current) seen.current = new Set()
    for (const id of ids) seen.current.add(id)
  }, [loaded, open, tasks, confirming])

  function select(id: string) {
    openingDetails.current = true
    setOpen(false)
    onSelect(id)
  }

  return <Popover.Root open={open} triggerId={triggerId} modal={false} onOpenChange={(next, event) => {
    if (confirming && !next) { event.cancel(); return }
    autoOpened.current = false
    openingDetails.current = false
    setOpen(next)
  }}>
    <Popover.Trigger ref={trigger} id={triggerId} className="rail-icon task-trigger" title={title}
      aria-label={active.length ? `当前聊天任务，${active.length} 项未结束` : title}>
      <ListChecks aria-hidden="true" />
      {active.length > 0 && <span className="task-count" aria-hidden="true">{active.length}</span>}
    </Popover.Trigger>
    <Popover.Portal>
      <Popover.Positioner align="end" sideOffset={8} collisionPadding={8} className="task-positioner">
        <Popover.Popup className="task-panel" initialFocus={() => !autoOpened.current}
          finalFocus={() => !openingDetails.current} aria-describedby={undefined}>
          <header className="task-panel-header">
            <Popover.Title>{overview ? "全部聊天任务" : title}</Popover.Title>
            {source !== "legacy" && hasSession && <button type="button" className="task-switch"
              onClick={() => setOverview(value => !value)}>{overview ? "当前聊天" : "全部聊天"}</button>}
            <Popover.Close className="rail-icon" aria-label="关闭任务浮窗"><X /></Popover.Close>
          </header>
          {overview ? <TaskIndex close={() => { openingDetails.current = true; setOpen(false) }} /> :
          <div className="task-panel-body">
            {!active.length && !finished.length && <p className="task-empty">{loaded ? "当前聊天暂无后台任务" : "正在读取任务…"}</p>}
            {running.length > 0 && <section><h3>进行中 <span>{running.length}</span></h3>
              <TaskRows tasks={running} onSelect={select} onAction={onAction} /></section>}
            {queued.length > 0 && <section><h3>排队中 <span>{queued.length}</span></h3>
              <TaskRows tasks={queued} onSelect={select} onAction={onAction} /></section>}
            {finished.length > 0 && <section>
              <button className="task-finished" type="button" aria-expanded={showFinished} onClick={() => setShowFinished(v => !v)}>
                已结束 <span>{finished.length}</span>{showFinished ? <ChevronDown /> : <ChevronRight />}
              </button>
              {showFinished && <TaskRows tasks={finished} onSelect={select} onAction={onAction} />}
            </section>}
          </div>}
        </Popover.Popup>
      </Popover.Positioner>
    </Popover.Portal>
  </Popover.Root>
}
