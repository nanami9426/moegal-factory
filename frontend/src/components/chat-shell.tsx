import { useEffect, useState, type ReactNode } from "react"
import { Dialog } from "@base-ui/react/dialog"
import { LogOut, PanelLeft, PanelLeftClose, SquarePen, X } from "lucide-react"
import type { useSessions } from "@/use-sessions"
import { useAccount } from "@/auth/session"
import { ProjectPicker, useProjects } from "@/workspaces/projects"
import { FilePanel } from "@/workspaces/file-panel"
import "@/workspaces/workspaces.css"
import { HistoryRow } from "./history-row"
import { Monogram } from "./monogram"

type History = ReturnType<typeof useSessions>

interface ShellProps {
  history: History
  activeId: string | null
  onHome: () => void
  onNew: () => void
  onSelect: (id: string) => void
  onDelete: (id: string) => Promise<void>
  workspaceId: string | null
  onWorkspace: (id: string | null) => void
  fileRevision: string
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

interface SidebarProps extends Omit<ShellProps, "children" | "workspaceId" | "onWorkspace" | "fileRevision"> {
  picker: ReactNode
  collapsed?: boolean
  mobile?: boolean
  onToggle: () => void
}

function Sidebar({ history, activeId, onHome, onNew, onSelect, onDelete, collapsed, mobile, picker, onToggle }: SidebarProps) {
  const { user, logout } = useAccount()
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
      <button type="button" className="sidebar-new new-chat" aria-label="新对话" title="新对话" onClick={onNew}>
        <SquarePen />{!collapsed && "新对话"}
      </button>
      {!collapsed && (
        <>
          {picker}
          <h2 className="history-heading">最近对话</h2>
          <div className="history-scroll">
            {history.error && <div className="history-status" role="status">历史加载失败
              <button type="button" onClick={history.refresh}>重试</button>
            </div>}
            {!history.sessions.length && !history.error && <p className="history-status">
              {history.loading ? "正在读取历史…" : "还没有历史对话"}
            </p>}
            {history.sessions.map(session => (
              <HistoryRow key={session.session_id} session={session} active={session.session_id === activeId}
                onSelect={onSelect} onDelete={onDelete} />
            ))}
          </div>
        </>
      )}
      <div className="account-menu">
        {!collapsed && <span title={user.username}>{user.username}</span>}
        <button aria-label="退出登录" title="退出登录" onClick={logout}>{collapsed ? <LogOut size={18} /> : "退出登录"}</button>
      </div>
    </nav>
  )
}

export function ChatShell({ history, activeId, onHome, onNew, onSelect, onDelete, children, workspaceId, onWorkspace, fileRevision }: ShellProps) {
  const projects = useProjects()
  const projectName = projects.items.find(p => p.id === workspaceId)?.name ?? "当前项目"
  const [collapsed, setCollapsed] = useState(false)
  const [drawerOpen, setDrawerOpen] = useState(false)
  const [deletedId, setDeletedId] = useState<string | null>(null)
  const title = history.sessions.find(session => session.session_id === activeId)?.title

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

  return (
    <Dialog.Root open={drawerOpen} onOpenChange={open => {
      setDrawerOpen(open)
      if (open) void history.refresh()
    }}>
      <div className="chat-shell">
        <aside className={collapsed ? "desktop-sidebar collapsed" : "desktop-sidebar"}>
          <Sidebar history={history} activeId={activeId} onHome={onHome} onNew={onNew} onSelect={onSelect} onDelete={deleteSession}
            picker={<ProjectPicker projects={projects} selected={workspaceId} onSelect={onWorkspace} />}
            collapsed={collapsed} onToggle={() => setCollapsed(value => !value)} />
        </aside>
        <div className="chat-page">
          <header className="masthead">
            <Dialog.Trigger aria-label="打开历史侧栏" className="rail-icon mobile-only"><PanelLeft /></Dialog.Trigger>
            <span className="thread-title" title={title}>{title ?? (activeId ? "聊天对话" : "新对话")}</span>
            {workspaceId && <FilePanel key={workspaceId} workspaceId={workspaceId} name={projectName} revision={fileRevision} />}
          </header>
          {children}
        </div>
      </div>
      <div className="deletion-notice" role="status" aria-live="polite" aria-atomic="true">
        {deletedId && <span key={deletedId}>已删除</span>}
      </div>
      <Dialog.Portal>
        <Dialog.Backdrop className="history-backdrop" />
        <Dialog.Popup className="history-drawer" aria-describedby={undefined}>
          <Dialog.Title className="sr-only">聊天历史</Dialog.Title>
          <Sidebar history={history} activeId={activeId} mobile onToggle={() => setDrawerOpen(false)}
            picker={<ProjectPicker projects={projects} selected={workspaceId} onSelect={id => { setDrawerOpen(false); onWorkspace(id) }} />}
            onHome={() => { setDrawerOpen(false); onHome() }}
            onNew={() => { setDrawerOpen(false); onNew() }}
            onDelete={deleteSession}
            onSelect={id => { setDrawerOpen(false); onSelect(id) }} />
        </Dialog.Popup>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
