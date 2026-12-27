import { Cloud, LogOut, Settings } from "lucide-react"
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu"
import { useAccount, useConnections } from "./session"
import { UserAvatar } from "./user-avatar"

export function AccountMenu({ side, onSettings }: { side: "right" | "top"; onSettings: () => void }) {
  const { user, logout, source } = useAccount()
  const { secondary, cloudState, refreshCloud, requestLogin } = useConnections()
  const label = `账号菜单（${user.username}）`

  return <DropdownMenu modal={false}>
    <DropdownMenuTrigger className="rail-icon account-avatar" aria-label={label} title={label}>
      <UserAvatar size={28} alt="" />
    </DropdownMenuTrigger>
    <DropdownMenuContent side={side} align={side === "right" ? "end" : "start"}>
      <DropdownMenuItem onClick={onSettings}><Settings aria-hidden="true" />设置</DropdownMenuItem>
      {source === "local" && (cloudState === "guest" || cloudState === "offline") && (
        cloudState === "offline"
          ? <DropdownMenuItem onClick={refreshCloud}><Cloud />重新连接云端</DropdownMenuItem>
          : <DropdownMenuItem onClick={() => requestLogin("account")}><Cloud />登录</DropdownMenuItem>
      )}
      {source === "legacy" && <DropdownMenuItem onClick={logout}><LogOut aria-hidden="true" />退出登录</DropdownMenuItem>}
      {(secondary || source === "cloud") && <DropdownMenuItem onClick={secondary?.logout ?? logout}>
        <LogOut aria-hidden="true" />退出登录
      </DropdownMenuItem>}
    </DropdownMenuContent>
  </DropdownMenu>
}
