import { useEffect, useState, type ReactNode } from "react"
import { Dialog } from "@base-ui/react/dialog"
import { PanelLeft, PanelLeftClose, SquarePen, X } from "lucide-react"
import type { useSessions } from "@/use-sessions"
import { Monogram } from "./monogram"

type History = ReturnType<typeof useSessions>

interface ShellProps {
  history: History
  activeId: string | null
  onHome: () => void
  onNew: () => void
  onSelect: (id: string) => void
  children: ReactNode
}

const shortDate = new Intl.DateTimeFormat("zh-CN", { month: "numeric", day: "numeric" })
const shortTime = new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", hour12: false })

function activityLabel(value: string) {
  const date = new Date(value)
  return (date.toDateString() === new Date().toDateString() ? shortTime : shortDate).format(date)
}

function HomeLink({ onHome, showName = false }: { onHome: () => void; showName?: boolean }) {
  return (
    <a href="/" className={showName ? "home-link brand" : "home-link rail-icon"}
      aria-label={showName ? "Moegal 主页" : "返回主页"} title="返回主页"
      onClick={event => {
        if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return
        event.preventDefault()
        onHome()
      }}>
      <Monogram size="brand" />{showName && <span>Moegal</span>}
    </a>
  )
}

interface SidebarProps extends Omit<ShellProps, "children"> {
  collapsed?: boolean
  mobile?: boolean
  onToggle: () => void
}

function Sidebar({ history, activeId, onHome, onNew, onSelect, collapsed, mobile, onToggle }: SidebarProps) {
  return (
    <nav className="sidebar-content" aria-label="聊天导航">
      <div className="sidebar-top">
        {!collapsed && <HomeLink showName onHome={onHome} />}
        <button type="button" className="rail-icon" onClick={onToggle}
          aria-label={mobile ? "关闭历史侧栏" : collapsed ? "展开历史侧栏" : "折叠历史侧栏"}
          title={mobile ? "关闭历史侧栏" : collapsed ? "展开历史侧栏" : "折叠历史侧栏"}>
          {mobile ? <X /> : collapsed ? <PanelLeft /> : <PanelLeftClose />}
        </button>
      </div>
      <button type="button" className="sidebar-new" aria-label="新对话" title="新对话" onClick={onNew}>
        <SquarePen />{!collapsed && "新对话"}
      </button>
      {!collapsed && (
        <>
          <h2 className="history-heading">最近对话</h2>
          <div className="history-scroll">
            {history.error && <div className="history-status" role="status">历史加载失败
              <button type="button" onClick={history.refresh}>重试</button>
            </div>}
            {!history.sessions.length && !history.error && <p className="history-status">
              {history.loading ? "正在读取历史…" : "还没有历史对话"}
            </p>}
            {history.sessions.map(session => (
              <button type="button" className="history-row" key={session.session_id} title={session.title}
                aria-label={session.title} aria-current={session.session_id === activeId ? "page" : undefined}
                onClick={() => onSelect(session.session_id)}>
                <span>{session.title}</span>
                <time dateTime={session.updated_at}>{activityLabel(session.updated_at)}</time>
              </button>
            ))}
          </div>
        </>
      )}
    </nav>
  )
}

export function ChatShell({ history, activeId, onHome, onNew, onSelect, children }: ShellProps) {
  const [collapsed, setCollapsed] = useState(false)
  const [drawerOpen, setDrawerOpen] = useState(false)
  const title = history.sessions.find(session => session.session_id === activeId)?.title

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
          <Sidebar history={history} activeId={activeId} onHome={onHome} onNew={onNew} onSelect={onSelect}
            collapsed={collapsed} onToggle={() => setCollapsed(value => !value)} />
        </aside>
        <div className="chat-page">
          <header className="masthead">
            <Dialog.Trigger aria-label="打开历史侧栏" className="rail-icon mobile-only"><PanelLeft /></Dialog.Trigger>
            <span className="thread-title" title={title}>{title ?? (activeId ? "聊天对话" : "新对话")}</span>
            <div className="masthead-actions">
              <button type="button" className="rail-icon mobile-only" aria-label="新对话" onClick={onNew}><SquarePen /></button>
              <HomeLink onHome={onHome} />
            </div>
          </header>
          {children}
        </div>
      </div>
      <Dialog.Portal>
        <Dialog.Backdrop className="history-backdrop" />
        <Dialog.Popup className="history-drawer" aria-describedby={undefined}>
          <Dialog.Title className="sr-only">聊天历史</Dialog.Title>
          <Sidebar history={history} activeId={activeId} mobile onToggle={() => setDrawerOpen(false)}
            onHome={() => { setDrawerOpen(false); onHome() }}
            onNew={() => { setDrawerOpen(false); onNew() }}
            onSelect={id => { setDrawerOpen(false); onSelect(id) }} />
        </Dialog.Popup>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
