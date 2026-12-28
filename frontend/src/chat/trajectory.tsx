import { Fragment, useEffect, useLayoutEffect, useRef, useState } from "react"
import { ArrowDown, ChevronDown, ChevronRight, ChevronsDownUp, Clock3, Cpu, ListTree, MessageSquare, Minimize2, PanelRightClose, Terminal, TextQuote } from "lucide-react"
import { useAccount } from "@/auth/session"
import { sessionPath, type Turn } from "./session"
import { ModelDetails, Payload, type ModelNavigation } from "./trace-request"
import "./trajectory.css"

interface FailureReason { type?: string; status_code?: number; code?: string | number; provider_type?: string; message?: string }
interface Entry {
  id: string; kind: string; label: string; purpose: string; turn: string | null
  step: number | null; attempt: number | null; request_attempt?: number
  status: string; started: string | null; ended: string | null; revision: number
  source?: string; checkpoint?: string; job?: string; job_state?: string; call_id?: string
  contexts?: { id: string; label: string }[]
  retry_reason?: FailureReason; reason?: FailureReason; http_status?: number
  protocol?: "responses" | "chat_completions"
  usage?: { input_tokens?: number; output_tokens?: number; cache_read_tokens?: number }
  wire_version?: number; image_count?: number; media_revision?: number
  requested_by?: string; consumed_by?: string
  executions?: { id: string; name: string }[]
}
interface Page { items: Entry[]; before: string | null; cursor: number }
type Body = Record<string, unknown>
const states: Record<string, string> = {
  running: "进行中", completed: "已完成", failed: "失败", interrupted: "已中断", unchanged: "无需压缩",
  cancelled: "已取消", timed_out: "已超时",
}
const checkpoints: Record<string, string> = { saved: "检查点已保存", pending: "等待保存", discarded: "检查点未保存" }
const imageChanges: Record<string, string> = { saved: "图片卸载已保存", pending: "图片卸载等待保存", discarded: "图片卸载未保存" }
const kinds: Record<string, string> = { user: "输入", model: "模型调用", tool: "工具执行", context: "上下文注入", compaction: "上下文压缩", job: "后台任务结束" }
const icons = { user: MessageSquare, model: Cpu, tool: Terminal, context: TextQuote, compaction: Minimize2, job: Clock3 }

function merge(previous: Entry[], incoming: Entry[]) {
  const rows = new Map(previous.map(item => [item.id, item]))
  for (const item of incoming) {
    if ((rows.get(item.id)?.revision ?? -1) < item.revision) rows.set(item.id, item)
  }
  return [...rows.values()].sort((a, b) => a.id.localeCompare(b.id))
}

function duration(row: Entry) {
  if (!row.started || !row.ended) return ""
  const ms = Math.max(0, Date.parse(row.ended) - Date.parse(row.started))
  return ms < 1000 ? Math.round(ms) + " ms" : (ms / 1000).toFixed(1) + " s"
}

function failureSummary(row: Entry) {
  if (row.kind !== "model" || row.status !== "failed") return ""
  const reason = row.reason
  const status = reason?.status_code ?? row.http_status
  return [status != null && (row.http_status != null && row.http_status !== status
    ? `HTTP ${row.http_status} · 错误 ${status}` : `HTTP ${status}`),
    reason?.code ?? reason?.provider_type ?? (!status || status < 400 ? reason?.type : undefined), reason?.message]
    .filter(Boolean).join(" · ")
}

function streamText(chunks: unknown) {
  if (!Array.isArray(chunks)) return ""
  return chunks.map(chunk => chunk?.type === "response.output_text.delta"
    ? chunk.delta : chunk?.choices?.[0]?.delta?.content ?? "").join("")
}

function Inspector({ path, entry, onTask, onNavigate, navigation }: {
  path: string; entry: Entry; onTask: (id: string) => void; navigation?: ModelNavigation
  onNavigate: (id: string, tab?: ModelNavigation["tab"]) => void
}) {
  const { request } = useAccount()
  const [body, setBody] = useState<Body | null>(null)
  const [error, setError] = useState(false)
  const [retry, setRetry] = useState(0)
  const latest = useRef(entry.revision)
  latest.current = entry.revision
  const refresh = useRef<() => void>(() => {})
  useEffect(() => {
    const controller = new AbortController()
    let loading = false, seen = -1, cursor = 0, haveWireInput = false
    async function load() {
      if (loading || seen >= latest.current) return
      loading = true
      try {
        const query = seen < 0 ? "" : `?after_chunk=${cursor}&include_input=${!haveWireInput}`
        const response = await request(path + "/" + encodeURIComponent(entry.id) + query, { signal: controller.signal })
        if (!response.ok) throw new Error()
        const data = await response.json()
        if (controller.signal.aborted) return
        const first = seen < 0
        seen = data.revision
        cursor = data.chunk_cursor ?? 0
        if (data.source === "上游" && data.body.input != null) haveWireInput = true
        setBody(old => {
          if (first || !old) return data.body
          const next = { ...old, ...data.body }
          if (Array.isArray(old.chunks) && data.body.chunks) next.chunks = [...old.chunks, ...data.body.chunks]
          return next
        })
        setError(false)
      } catch {
        if (!controller.signal.aborted) setError(true)
        return
      } finally {
        loading = false
      }
      if (!controller.signal.aborted && seen < latest.current) void load()
    }
    refresh.current = load
    void load()
    return () => { controller.abort(); refresh.current = () => {} }
  }, [entry.id, path, request, retry])
  useEffect(() => { refresh.current() }, [entry.revision])
  const partial = streamText(body?.chunks)
  const links = (body?.links || entry) as Pick<Entry, "executions" | "requested_by" | "consumed_by">
  return <div className="trace-inspector">
    {entry.kind === "model" && <p>{entry.source === "上游" ? "上游请求" : entry.source}
      {entry.protocol && (entry.protocol === "responses" ? " · Responses" : " · Chat Completions")} · {entry.usage
        ? `输入 ${entry.usage.input_tokens ?? "—"} / 输出 ${entry.usage.output_tokens ?? "—"} token` : "用量未记录"}
      {entry.usage?.cache_read_tokens != null && ` · 缓存读取 ${entry.usage.cache_read_tokens} token`}</p>}
    {entry.checkpoint && <p>{(entry.kind === "model" ? imageChanges : checkpoints)[entry.checkpoint]}</p>}
    {entry.retry_reason && <Payload label="重试原因" value={entry.retry_reason} open />}
    {!!entry.contexts?.length && <div className="trace-contexts">本次请求使用的上下文
      {entry.contexts.map(ctx => <button type="button" key={ctx.id} className="trace-link"
        onClick={() => onNavigate(ctx.id)}>{ctx.label}</button>)}</div>}
    {entry.call_id && <p>工具调用 ID <code>{entry.call_id}</code></p>}
    <div className="trace-contexts">
      {links.executions?.map(e => <button type="button" className="trace-link" key={e.id}
        onClick={() => onNavigate(e.id)}>查看 {e.name} 执行</button>)}
      {links.requested_by && <button type="button" className="trace-link"
        onClick={() => onNavigate(links.requested_by!, "输出")}>查看发起调用的请求</button>}
      {links.consumed_by && <button type="button" className="trace-link"
        onClick={() => onNavigate(links.consumed_by!, "输入")}>查看使用此结果的请求</button>}
    </div>
    {entry.job && <button type="button" className="trace-link" onClick={() => onTask(entry.job!)}>查看后台任务</button>}
    {error && <p role="alert">无法读取记录。<button type="button" onClick={() => setRetry(v => v + 1)}>重试</button></p>}
    {!body && !error && <p role="status">正在读取详情…</p>}
    {body && <>
      <Payload label="错误" value={body.error} open />
      {entry.kind === "model" ? <ModelDetails endpoint={path + "/" + encodeURIComponent(entry.id)} body={body}
        source={entry.source} version={entry.wire_version} partial={partial} navigation={navigation}
        status={entry.status} /> : <>
        <Payload label="输入" value={body.input} open />
        <Payload label="结果" value={body.output} open />
      </>}
    </>}
  </div>
}

export function Trajectory({ sessionId, turns, onClose, onTask }: {
  sessionId: string; turns: Turn[]; onClose: () => void; onTask: (id: string) => void
}) {
  const { request, api } = useAccount()
  const path = sessionPath(sessionId) + "/trajectory"
  const [rows, setRows] = useState<Entry[]>([])
  const [before, setBefore] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [paging, setPaging] = useState(false)
  const [error, setError] = useState("")
  const [retry, setRetry] = useState(0)
  const [expanded, setExpanded] = useState(() => new Set<string>())
  const [navigation, setNavigation] = useState<ModelNavigation>()
  const [openTitles, setOpenTitles] = useState(() => new Set<string>())
  const [following, setFollowing] = useState(true)
  const follow = useRef(true)
  const panel = useRef<HTMLElement>(null)
  const scroll = useRef<HTMLDivElement>(null)
  const pageController = useRef<AbortController | null>(null)
  const anchor = useRef<{ id: string; top: number } | null>(null)
  const jumpTo = useRef<string | null>(null)
  function track(value: boolean) { follow.current = value; setFollowing(value) }
  useLayoutEffect(() => { panel.current?.focus({ preventScroll: true }) }, [])
  useEffect(() => {
    function close(event: KeyboardEvent) {
      if (event.key === "Escape" && !event.defaultPrevented && !document.querySelector(".image-preview-overlay")) {
        event.preventDefault(); onClose()
      }
    }
    document.addEventListener("keydown", close)
    return () => document.removeEventListener("keydown", close)
  }, [onClose])
  useLayoutEffect(() => {
    const id = jumpTo.current
    if (id && expanded.has(id)) {
      const row = scroll.current?.querySelector<HTMLElement>('[data-entry="' + CSS.escape(id) + '"] button')
      if (row) {
        row.focus({ preventScroll: true })
        row.scrollIntoView({ block: "nearest" })
        jumpTo.current = null
      }
    }
  }, [expanded, rows, openTitles])
  useEffect(() => {
    const ctl = new AbortController()
    let source: EventSource | undefined
    setLoading(true)
    async function open() {
      try {
        const response = await request(path, { signal: ctl.signal })
        if (!response.ok) throw new Error()
        const page: Page = await response.json()
        if (ctl.signal.aborted) return
        setRows(page.items); setBefore(page.before); setError(""); setLoading(false)
        source = api.events(path + "/events?after=" + page.cursor)
        source.onopen = () => setError("")
        source.onmessage = event => {
          if (ctl.signal.aborted) return
          const data = JSON.parse(event.data)
          if (data.deleted) { source?.close(); setError("这段对话已删除。"); return }
          setRows(old => merge(old, data.items))
        }
        source.onerror = () => setError("轨迹连接已断开。")
      } catch {
        if (!ctl.signal.aborted) { setLoading(false); setError("暂时无法读取对话轨迹。") }
      }
    }
    void open()
    return () => { ctl.abort(); source?.close(); pageController.current?.abort() }
  }, [api, path, request, retry])

  useLayoutEffect(() => {
    const el = scroll.current
    if (!el) return
    if (anchor.current) {
      const node = el.querySelector<HTMLElement>('[data-entry="' + CSS.escape(anchor.current.id) + '"]')
      if (node) el.scrollTop += node.getBoundingClientRect().top - anchor.current.top
      anchor.current = null
    } else if (follow.current) el.scrollTop = el.scrollHeight
  }, [rows])
  async function earlier() {
    if (!before || pageController.current) return
    const ctl = new AbortController()
    pageController.current = ctl
    setPaging(true); track(false)
    try {
      const response = await request(path + "?before=" + encodeURIComponent(before), { signal: ctl.signal })
      if (!response.ok) throw new Error()
      const page: Page = await response.json()
      if (ctl.signal.aborted) return
      const node = scroll.current?.querySelector<HTMLElement>("[data-entry]")
      if (node) anchor.current = { id: node.dataset.entry!, top: node.getBoundingClientRect().top }
      setRows(old => merge(old, page.items)); setBefore(page.before)
    } catch {
      if (!ctl.signal.aborted) setError("暂时无法读取较早的记录。")
    } finally {
      pageController.current = null
      if (!ctl.signal.aborted) setPaging(false)
    }
  }
  function toggleEntry(id: string) {
    jumpTo.current = null
    setNavigation(undefined)
    track(false)
    setExpanded(old => {
      const next = new Set(old)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }
  function collapseAll() {
    jumpTo.current = null
    setNavigation(undefined)
    setExpanded(new Set())
    setOpenTitles(new Set())
  }
  async function openEntry(id: string, tab?: ModelNavigation["tab"]) {
    jumpTo.current = id
    setNavigation(tab ? { id, tab } : undefined)
    track(false)
    setExpanded(old => new Set(old).add(id))
    let target = rows.find(row => row.id === id)
    if (!target) {
      try {
        const response = await request(path + "/" + encodeURIComponent(id))
        if (!response.ok) throw new Error()
        const row = await response.json()
        target = row
        setRows(old => merge(old, [row]))
      } catch {
        if (jumpTo.current === id) jumpTo.current = null
        setExpanded(old => {
          const next = new Set(old)
          next.delete(id)
          return next
        })
        setError("暂时无法读取关联记录。")
      }
    }
    if (target?.purpose === "自动命名") {
      const key = JSON.stringify([target.turn, target.attempt])
      setOpenTitles(old => new Set(old).add(key))
    }
  }
  const titles = new Map(turns.map((turn, i) => [turn.id, `第 ${i + 1} 轮 · ${turn.user}`]))
  return <aside className="trajectory" aria-label="对话轨迹" ref={panel} tabIndex={-1}>
    <header className="trace-heading"><ListTree size={18} /><h2>对话轨迹</h2>
      <button type="button" className="rail-icon" aria-label="全部收起" title="全部收起" disabled={!expanded.size && !openTitles.size}
        onClick={collapseAll}><ChevronsDownUp /></button>
      <button type="button" className="rail-icon" aria-label="关闭对话轨迹" onClick={onClose}><PanelRightClose /></button></header>
    {error && <p className="trace-notice" role="alert">{error} <button type="button" onClick={() => setRetry(v => v + 1)}>重新连接</button></p>}
    <div ref={scroll} className="trace-scroll" onScroll={e => {
      const el = e.currentTarget
      track(el.scrollHeight - el.scrollTop - el.clientHeight < 12)
    }}>
      {before && <button type="button" className="trace-previous" onClick={earlier} disabled={paging}>{paging ? "正在读取…" : "加载较早记录"}</button>}
      {loading ? <p className="trace-notice" role="status">正在读取轨迹…</p>
        : !rows.length && !error && <p className="trace-notice">暂无轨迹记录。</p>}
      {rows.map((row, i) => {
        const prev = rows[i - 1]
        const isExpanded = expanded.has(row.id)
        const at = row.started
        const newTurn = !prev || row.turn !== prev.turn || row.attempt !== prev.attempt
        const Icon = icons[row.kind as keyof typeof icons] ?? ListTree
        const name = row.turn && titles.get(row.turn) || row.purpose
        const titleGroup = row.purpose === "自动命名"
        const failure = failureSummary(row)
        const groupKey = JSON.stringify([row.turn, row.attempt])
        const titleOpen = openTitles.has(groupKey)
        return <Fragment key={row.id}>
          {newTurn && <h3 className="trace-turn" title={name}>{name}{row.attempt && row.attempt > 1 ? ` · 第 ${row.attempt} 次尝试` : ""}</h3>}
          {titleGroup && (newTurn || prev?.purpose !== row.purpose) &&
            <button type="button" className="trace-group" aria-expanded={titleOpen}
              onClick={() => setOpenTitles(old => {
                const next = new Set(old)
                if (next.has(groupKey)) next.delete(groupKey)
                else next.add(groupKey)
                return next
              })}>{titleOpen ? "▾" : "▸"} 自动命名</button>}
          {(!titleGroup || titleOpen) && <>
          {(newTurn || row.step !== prev.step || row.purpose !== prev.purpose) && <div className="trace-step">
            {row.purpose}{row.step ? ` · 步骤 ${row.step}` : ""}</div>}
          <article data-entry={row.id} className="trace-entry">
            <button type="button" className="trace-row" aria-expanded={isExpanded} onClick={() => toggleEntry(row.id)}>
              <Icon size={15} /><span className="trace-main"><strong>{row.label}</strong>
                <small>{kinds[row.kind]}{row.request_attempt && row.request_attempt > 1 ? ` · 重试 ${row.request_attempt - 1}` : ""}
                  {row.image_count != null && ` · ${row.image_count} 张图片`}
                  {at && <time dateTime={at} title={new Date(at).toLocaleString("zh-CN")}>
                    {" · " + new Date(at).toLocaleTimeString("zh-CN", { hour12: false })}</time>}
                  {duration(row) && " · " + duration(row)}</small>
                {failure && <small className="trace-failure" title={failure}>{failure}</small>}</span>
              <span className="trace-state" data-state={row.job_state ?? row.status}>{states[row.job_state ?? row.status]}</span>
              {isExpanded ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
            </button>
            {isExpanded && <Inspector key={row.media_revision || 0} path={path} entry={row} onTask={onTask}
              onNavigate={openEntry} navigation={navigation?.id === row.id ? navigation : undefined} />}
          </article>
          </>}
        </Fragment>
      })}
    </div>
    {!following && <button type="button" className="trace-latest" onClick={() => {
      collapseAll(); track(true); if (scroll.current) scroll.current.scrollTop = scroll.current.scrollHeight
    }}><ArrowDown size={14} />回到最新</button>}
  </aside>
}
