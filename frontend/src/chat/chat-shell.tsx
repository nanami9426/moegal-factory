import { useEffect, useId, useRef, useState, type ReactNode, type RefObject } from "react"
import { Dialog } from "@base-ui/react/dialog"
import { ChevronRight, Folder, FolderOpen, LogOut, PanelLeft, PanelLeftClose, SquarePen, X } from "lucide-react"
import type { SessionSummary } from "./session"
import type { useSessions } from "./use-sessions"
import { useAccount } from "@/auth/session"
import { CreateProjectDialog } from "@/workspaces/projects"
import type { useProjects } from "@/workspaces/use-projects"
import { ProjectActions } from "@/workspaces/project-actions"
import { FilePanel } from "@/workspaces/file-panel"
import "@/workspaces/workspaces.css"
import { HistoryRow } from "./history-row"
import { Monogram } from "@/components/monogram"

type History = ReturnType<typeof useSessions>

interface ShellProps {
  history: History
  activeId: string | null
  onHome: () => void
  onNew: (workspaceId: string | null) => void
  onCreated: (id: string) => void
  onDelete: (id: string) => Promise<void>
  workspaceId: string | null
  projects: ReturnType<typeof useProjects>
  composerRef: RefObject<HTMLTextAreaElement | null>
  fileRevision: string
  taskPanel: ReactNode
  traceButton: ReactNode
  children: ReactNode
}

function HomeLink({ onHome }: { onHome: () => void }) {
  return (
    <a href="/" className="home-link brand" aria-label="Moegal 主页" title="返回主页"
      onClick={event => {
        if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return
        event.preventDefault()
        onHome()
      }}>
      <Monogram size="brand" /><span>Moegal</span>
    </a>
  )
}

interface SidebarProps extends Omit<ShellProps, "children" | "workspaceId" | "fileRevision" | "taskPanel" | "traceButton"> {
  onSelect?: () => void
  expanded: Set<string>
  onToggleProject: (id: string) => void
  collapsed?: boolean
  mobile?: boolean
  onToggle: () => void
}

function Sidebar({ history, activeId, onHome, onNew, onSelect, onDelete, collapsed, mobile, projects, expanded,
  onToggleProject, onCreated, composerRef, onToggle }: SidebarProps) {
  const { user, logout } = useAccount()
  const navId = useId()
  const groups = new Map<string | null, SessionSummary[]>()
  for (const session of history.sessions) {
    const key = session.workspace_id ?? null
    const group = groups.get(key)
    if (group) group.push(session)
    else groups.set(key, [session])
  }
  function historyRows(rows: SessionSummary[] | undefined) {
    return rows?.map(session => <HistoryRow key={session.session_id} session={session}
      active={session.session_id === activeId} onSelect={onSelect} onDelete={onDelete} />)
  }
  return (
    <nav className="sidebar-content" aria-label="聊天导航">
      <div className="sidebar-top">
        {!collapsed && <HomeLink onHome={onHome} />}
        <button type="button" className="rail-icon" onClick={onToggle}
          aria-label={mobile ? "关闭历史侧栏" : collapsed ? "展开历史侧栏" : "折叠历史侧栏"}
          title={mobile ? "关闭历史侧栏" : collapsed ? "展开历史侧栏" : "折叠历史侧栏"}>
          {mobile ? <X /> : collapsed ? <PanelLeft /> : <PanelLeftClose />}
        </button>
      </div>
      <button type="button" className="sidebar-new new-chat" aria-label="新对话" title="新对话" onClick={() => onNew(null)}>
        <SquarePen />{!collapsed && "新对话"}
      </button>
      {!collapsed && (
        <div className="history-scroll">
          {history.error && <div className="history-status" role="status">历史加载失败
            <button type="button" onClick={history.refresh}>重试</button>
          </div>}
          <section aria-labelledby={navId + "-projects"}>
            <div className="project-heading">
              <h2 className="history-heading" id={navId + "-projects"}>项目</h2>
              <CreateProjectDialog create={projects.create} onCreated={onCreated} composerRef={composerRef} />
            </div>
            {projects.error && <div className="history-status" role="status">项目加载失败
              <button type="button" onClick={projects.load}>重试</button>
            </div>}
            {projects.items.map(project => {
              const open = expanded.has(project.id)
              const listId = navId + project.id
              const rows = groups.get(project.id)
              return <div key={project.id} className="project-branch">
                <div className="project-row">
                  <button type="button" className="project-disclosure" aria-expanded={open} aria-controls={listId}
                    title={project.name} onClick={() => onToggleProject(project.id)}>
                    <ChevronRight className="disclosure-arrow" aria-hidden="true" />
                    {open ? <FolderOpen aria-hidden="true" /> : <Folder aria-hidden="true" />}
                    <span>{project.name}</span>
                  </button>
                  <ProjectActions name={project.name} onNew={() => onNew(project.id)} onRemove={() => projects.remove(project.id)} />
                </div>
                <div id={listId} className="project-chats" hidden={!open}>
                  {open && (rows?.length ? historyRows(rows) : !history.error && <p className="history-status">
                    {history.loading ? "正在读取…" : "暂无聊天"}</p>)}
                </div>
              </div>
            })}
          </section>
          <section aria-labelledby={navId + "-recent"}>
            <h2 className="history-heading" id={navId + "-recent"}>最近</h2>
            {!groups.has(null) && !history.error && <p className="history-status">
              {history.loading ? "正在读取历史…" : "还没有普通聊天"}
            </p>}
            {historyRows(groups.get(null))}
          </section>
        </div>
      )}
      <div className="account-menu">
        {!collapsed && <span title={user.username}>{user.username}</span>}
        <button aria-label="退出登录" title="退出登录" onClick={logout}>{collapsed ? <LogOut size={18} /> : "退出登录"}</button>
      </div>
    </nav>
  )
}

export function ChatShell({ history, activeId, onHome, onNew, onDelete, children, workspaceId, projects,
  composerRef, onCreated, fileRevision, taskPanel, traceButton }: ShellProps) {
  const projectName = projects.items.find(p => p.id === workspaceId)?.name ?? "当前项目"
  const [collapsed, setCollapsed] = useState(false)
  const [drawerOpen, setDrawerOpen] = useState(false)
  const [expanded, setExpanded] = useState(new Set<string>())
  const focusComposer = useRef(false)
  const [deletedId, setDeletedId] = useState<string | null>(null)
  const title = history.sessions.find(session => session.session_id === activeId)?.title

  useEffect(() => {
    if (workspaceId) setExpanded(previous => previous.has(workspaceId) ? previous : new Set(previous).add(workspaceId))
  }, [workspaceId])

  function toggleProject(id: string) {
    setExpanded(previous => {
      const next = new Set(previous)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  useEffect(() => {
    if (!activeId && focusComposer.current && !drawerOpen) composerRef.current?.focus()
  }, [activeId, workspaceId, drawerOpen, composerRef])

  function startChat(id: string | null) {
    if (id) setExpanded(previous => new Set(previous).add(id))
    focusComposer.current = true
    setDrawerOpen(false)
    onNew(id)
  }

  function projectCreated(id: string) {
    focusComposer.current = true
    setDrawerOpen(false)
    onCreated(id)
  }

  async function deleteSession(id: string) {
    await onDelete(id)
    setDeletedId(id)
    if (id === activeId) setDrawerOpen(false)
  }

  useEffect(() => {
    if (!deletedId) return
    const timer = window.setTimeout(() => setDeletedId(null), 3000)
    return () => window.clearTimeout(timer)
  }, [deletedId])

  useEffect(() => {
    const desktop = window.matchMedia("(min-width: 768px)")
    const onResize = () => { if (desktop.matches) setDrawerOpen(false) }
    desktop.addEventListener("change", onResize)
    return () => desktop.removeEventListener("change", onResize)
  }, [])

  const sidebarProps = { history, activeId, expanded, projects, composerRef, onToggleProject: toggleProject,
    onCreated: projectCreated, onNew: startChat, onDelete: deleteSession }
  return (
    <Dialog.Root open={drawerOpen} onOpenChange={open => {
      setDrawerOpen(open)
      if (open) { focusComposer.current = false; void history.refresh() }
    }}>
      <div className="chat-shell">
        <aside className={collapsed ? "desktop-sidebar collapsed" : "desktop-sidebar"}>
          <Sidebar {...sidebarProps} onHome={onHome}
            collapsed={collapsed} onToggle={() => setCollapsed(value => !value)} />
        </aside>
        <div className="chat-page">
          <header className="masthead">
            <Dialog.Trigger aria-label="打开历史侧栏" className="rail-icon mobile-only"><PanelLeft /></Dialog.Trigger>
            <span className="thread-title" title={title}>{title ?? (activeId ? "聊天对话" : "新对话")}</span>
            <div className="chat-toolbar">
              {traceButton}
              {(workspaceId || activeId) && <FilePanel key={"files-" + (workspaceId || activeId)} workspaceId={workspaceId} sessionId={activeId} name={workspaceId ? projectName : title || "本对话"} revision={fileRevision} />}
              {taskPanel}
            </div>
          </header>
          <div className="chat-workarea">{children}</div>
        </div>
      </div>
      <div className="toast-notice" role="status" aria-live="polite" aria-atomic="true">
        {deletedId && <span key={deletedId}>已删除</span>}
      </div>
      <Dialog.Portal>
        <Dialog.Backdrop className="history-backdrop" />
        <Dialog.Popup className="history-drawer" aria-describedby={undefined}
          finalFocus={() => focusComposer.current ? composerRef.current : true}>
          <Dialog.Title className="sr-only">聊天历史</Dialog.Title>
          <Sidebar {...sidebarProps} mobile onToggle={() => setDrawerOpen(false)}
            onHome={() => { focusComposer.current = true; setDrawerOpen(false); onHome() }}
            onSelect={() => setDrawerOpen(false)} />
        </Dialog.Popup>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
