import { useEffect, useId, useImperativeHandle, useRef, useState, type Ref } from "react"
import { Popover } from "@base-ui/react/popover"
import { ArrowLeft, ChevronDown, ChevronRight, ListChecks, X } from "lucide-react"

import type { BackgroundTask } from "./session"
import { isActiveTask, TaskDetails, taskLabel, taskTone } from "./task-activity"
import "./tasks.css"

export interface TaskPanelHandle { showTask: (id: string) => void }

function TaskRows({ tasks, onSelect }: { tasks: BackgroundTask[]; onSelect: (id: string) => void }) {
  return <ul className="task-rows">{tasks.map(task => <li key={task.id}>
    <button type="button" onClick={() => onSelect(task.id)}>
      <span className="task-dot" data-tone={taskTone(task)} aria-hidden="true" />
      <span className="task-name">{task.description}</span>
      <span className="task-row-state">{task.cancel_requested && isActiveTask(task) ? "正在取消" : taskLabel(task)}</span>
      <ChevronRight aria-hidden="true" />
    </button>
  </li>)}</ul>
}

export function TaskPanel({ ref, sessionId, tasks, loaded }: {
  ref: Ref<TaskPanelHandle>; sessionId: string; tasks: BackgroundTask[]; loaded: boolean
}) {
  const triggerId = useId()
  const [open, setOpen] = useState(false)
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [showFinished, setShowFinished] = useState(false)
  const seen = useRef<Set<string> | null>(null)
  const autoOpened = useRef(false)
  const back = useRef<HTMLButtonElement>(null)
  const selected = tasks.find(t => t.id === selectedId)
  const active = tasks.filter(isActiveTask)
  const running = active.filter(t => t.state !== "queued")
  const queued = active.filter(t => t.state === "queued").sort((a, b) => (a.queued_at ?? a.created) - (b.queued_at ?? b.created))
  const finished = tasks.filter(t => !isActiveTask(t)).sort((a, b) =>
    (b.notice ? Date.parse(b.notice.at) : b.created * 1000) - (a.notice ? Date.parse(a.notice.at) : a.created * 1000))

  useEffect(() => {
    if (!loaded) return
    const ids = tasks.map(t => t.id)
    if (seen.current && ids.some(id => !seen.current!.has(id)) && !open) {
      autoOpened.current = true
      setSelectedId(null)
      setOpen(true)
    }
    if (!seen.current) seen.current = new Set()
    for (const id of ids) seen.current.add(id)
  }, [loaded, open, tasks])

  useImperativeHandle(ref, () => ({
    showTask(id) {
      autoOpened.current = false
      setSelectedId(id)
      setOpen(true)
    },
  }), [])

  useEffect(() => {
    if (open && selectedId) back.current?.focus({ preventScroll: true })
  }, [open, selectedId])

  return <Popover.Root open={open} triggerId={triggerId} modal={false} onOpenChange={next => {
    autoOpened.current = false
    setOpen(next)
    setSelectedId(null)
  }}>
    <Popover.Trigger id={triggerId} className="rail-icon task-trigger" title="当前聊天任务"
      aria-label={active.length ? `当前聊天任务，${active.length} 项未结束` : "当前聊天任务"}>
      <ListChecks aria-hidden="true" />
      {active.length > 0 && <span className="task-count" aria-hidden="true">{active.length}</span>}
    </Popover.Trigger>
    <Popover.Portal>
      <Popover.Positioner align="end" sideOffset={8} collisionPadding={8} className="task-positioner">
        <Popover.Popup className="task-panel" initialFocus={() => !autoOpened.current} aria-describedby={undefined}>
          <header className="task-panel-header">
            {selected && <button type="button" className="rail-icon" aria-label="返回任务列表" ref={back}
              onClick={() => setSelectedId(null)}><ArrowLeft /></button>}
            <Popover.Title>{selected ? "任务详情" : "当前聊天任务"}</Popover.Title>
            <Popover.Close className="rail-icon" aria-label="关闭任务浮窗"><X /></Popover.Close>
          </header>
          <div className="task-panel-body">
            {selected ? <>
              <div className="task-detail-name"><h3>{selected.description}</h3>
                <span className="task-state-pill" data-tone={taskTone(selected)}>{taskLabel(selected)}</span></div>
              <TaskDetails key={selected.id} task={selected} sessionId={sessionId} />
            </> : <>
              {!tasks.length && <p className="task-empty">{loaded ? "当前聊天暂无后台任务" : "正在读取任务…"}</p>}
              {running.length > 0 && <section><h3>进行中 <span>{running.length}</span></h3>
                <TaskRows tasks={running} onSelect={setSelectedId} /></section>}
              {queued.length > 0 && <section><h3>排队中 <span>{queued.length}</span></h3>
                <TaskRows tasks={queued} onSelect={setSelectedId} /></section>}
              {finished.length > 0 && <section>
                <button className="task-finished" type="button" aria-expanded={showFinished} onClick={() => setShowFinished(v => !v)}>
                  已结束 <span>{finished.length}</span>{showFinished ? <ChevronDown /> : <ChevronRight />}
                </button>
                {showFinished && <TaskRows tasks={finished} onSelect={setSelectedId} />}
              </section>}
            </>}
          </div>
        </Popover.Popup>
      </Popover.Positioner>
    </Popover.Portal>
  </Popover.Root>
}
