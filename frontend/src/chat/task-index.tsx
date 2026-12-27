import { useEffect, useState } from "react"
import { Cloud, Monitor } from "lucide-react"
import { useNavigate } from "react-router"
import { sourceNames } from "@/api/client"
import { useConnections, type AccountSession } from "@/auth/session"
import { chatPath } from "./chat-path"
import type { BackgroundTask } from "./session"
import { isActiveTask, labels } from "./task-activity"

interface TaskSummary extends Pick<BackgroundTask, "id" | "description" | "state" | "progress" | "cancel_requested"> {
  created: string
  session_id: string
  workspace_id: string | null
}

interface Page {
  scope: string
  tasks: TaskSummary[]
  failed: boolean
}

/** 只在浮窗打开时查询目录。一侧的超时不阻塞另一侧显示或刷新。 */
function useTaskIndex(account: AccountSession | null) {
  const [page, setPage] = useState<Page>()
  const [attempt, setAttempt] = useState(0)
  const scope = account?.scope
  const request = account?.request
  useEffect(() => {
    if (!scope || !request) { setPage(undefined); return }
    const ctl = new AbortController()
    let timer: number | undefined
    const load = async () => {
      try {
        const response = await request("/tasks", {
          cache: "no-store", signal: AbortSignal.any([ctl.signal, AbortSignal.timeout(8000)]),
        })
        if (!response.ok) throw new Error()
        const tasks: TaskSummary[] = await response.json()
        if (!Array.isArray(tasks)) throw new Error()
        if (ctl.signal.aborted) return
        setPage({ scope, tasks, failed: false })
        timer = window.setTimeout(load, 4000)
      } catch {
        if (!ctl.signal.aborted) setPage({ scope, tasks: [], failed: true })
      }
    }
    void load()
    return () => { ctl.abort(); window.clearTimeout(timer) }
  }, [request, scope, attempt])
  return { account, page: page?.scope === scope ? page : undefined, retry: () => setAttempt(value => value + 1) }
}

export function TaskIndex({ close }: { close: () => void }) {
  const navigate = useNavigate()
  const { primary, secondary } = useConnections()
  const lists = [useTaskIndex(primary), useTaskIndex(secondary)]
  const rows = lists.flatMap(({ account, page }) => account && page
    ? page.tasks.map(task => ({ task, account })) : [])
  rows.sort((a, b) => Number(isActiveTask(b.task)) - Number(isActiveTask(a.task))
    || Date.parse(b.task.created) - Date.parse(a.task.created))
  return <div className="task-panel-body">
    {lists.map(({ account, page, retry }) => account && (!page || page.failed) &&
      <p className="history-status" key={account.scope}>{sourceNames[account.source]}
        {page ? <>任务加载失败 <button onClick={retry}>重试</button></> : "任务加载中…"}
      </p>)}
    {!rows.length && lists.every(({ page, account }) => !account || page && !page.failed) &&
      <p className="task-empty">暂无后台任务</p>}
    <ul className="task-rows">{rows.map(({ task, account }) => {
      const Icon = account.source === "local" ? Monitor : Cloud
      const status = task.cancel_requested && isActiveTask(task) ? "正在结束" : labels[task.state]
      return <li key={account.scope + ":" + task.id}>
        <button type="button" className="task-row-open" onClick={() => {
          close()
          void navigate(chatPath(task.workspace_id, task.session_id, account.source), {
            state: { taskId: task.id, taskScope: account.scope },
          })
        }}>
          <span className="task-location"><Icon aria-hidden="true" /></span>
          <span className="task-name">{task.description}
            <small className="task-index-status">{sourceNames[account.source]} · {status}
              {isActiveTask(task) && task.progress != null && " " + task.progress + "%"}
            </small>
          </span>
        </button>
      </li>
    })}</ul>
  </div>
}
