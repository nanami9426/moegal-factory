import type { ReactNode } from "react"
import { ArrowLeft, Boxes, SquareTerminal, UserRound } from "lucide-react"
import { NavLink, useLocation } from "react-router"
import { useAccount } from "./session"
import { pagePath, sourceNames } from "@/api/client"
import "./settings.css"

interface SettingsProps {
  onReturnToChat: () => void
  children: ReactNode
}

export function SettingsPage({ onReturnToChat, children }: SettingsProps) {
  const { source } = useAccount()
  const { pathname, state } = useLocation()
  return (
    <div className="settings-shell">
      <aside className="settings-sidebar">
        <header>
          <button type="button" className="settings-back" onClick={onReturnToChat}>
            <ArrowLeft aria-hidden="true" />返回聊天
          </button>
          <span>{source === "legacy" ? "设置" : sourceNames[source] + "设置"}</span>
        </header>
        <nav className="settings-nav" aria-label="设置">
          <NavLink to={pagePath(source, "/settings/profile")} replace state={state}>
            <UserRound aria-hidden="true" />个人资料
          </NavLink>
          <NavLink to={pagePath(source, "/settings/models")} replace state={state}>
            <Boxes aria-hidden="true" />模型
          </NavLink>
          <NavLink to={pagePath(source, "/settings/execution")} replace state={state}>
            <SquareTerminal aria-hidden="true" />执行环境
          </NavLink>
        </nav>
      </aside>
      <main key={pathname} className="settings-main" aria-labelledby="settings-heading">
        {children}
      </main>
    </div>
  )
}
