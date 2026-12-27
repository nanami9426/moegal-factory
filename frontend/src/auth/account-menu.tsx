import { Cloud, LogOut, Monitor, Settings } from "lucide-react"
import { useNavigate } from "react-router"
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu"
import { useAccount, useConnections } from "./session"
import { UserAvatar } from "./user-avatar"

export function AccountMenu({ side, onSettings }: { side: "right" | "top"; onSettings: () => void }) {
  const { user, logout, source } = useAccount()
  const { primary, secondary, cloudState, refreshCloud } = useConnections()
  const navigate = useNavigate()
  const label = `账号菜单（${user.username}）`

  return <DropdownMenu modal={false}>
    <DropdownMenuTrigger className="rail-icon account-avatar" aria-label={label} title={label}>
      <UserAvatar size={28} alt="" />
    </DropdownMenuTrigger>
    <DropdownMenuContent side={side} align={side === "right" ? "end" : "start"}>
      <DropdownMenuItem onClick={onSettings}><Settings aria-hidden="true" />设置</DropdownMenuItem>
      {source === "cloud" && primary.source === "local" &&
        <DropdownMenuItem onClick={() => navigate("/local")}><Monitor />返回本机</DropdownMenuItem>}
      {source === "local" && cloudState !== "unconfigured" && (
        cloudState === "offline"
          ? <DropdownMenuItem onClick={refreshCloud}><Cloud />重新连接云端</DropdownMenuItem>
          : <DropdownMenuItem onClick={() => navigate("/cloud")}><Cloud />{secondary ? "打开云端" : "登录云端"}</DropdownMenuItem>
      )}
      {source === "legacy" && <DropdownMenuItem onClick={logout}><LogOut aria-hidden="true" />退出登录</DropdownMenuItem>}
      {(secondary || source === "cloud") && <DropdownMenuItem onClick={secondary?.logout ?? logout}>
        <LogOut aria-hidden="true" />退出云端账号
      </DropdownMenuItem>}
    </DropdownMenuContent>
  </DropdownMenu>
}
