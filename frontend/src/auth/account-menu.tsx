import { LogOut, Settings } from "lucide-react"
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu"
import { useAccount } from "./session"
import { UserAvatar } from "./user-avatar"

export function AccountMenu({ side, onSettings }: { side: "right" | "top"; onSettings: () => void }) {
  const { user, logout } = useAccount()
  const label = `账号菜单（${user.username}）`

  return <DropdownMenu modal={false}>
    <DropdownMenuTrigger className="rail-icon account-avatar" aria-label={label} title={label}>
      <UserAvatar size={28} alt="" />
    </DropdownMenuTrigger>
    <DropdownMenuContent side={side} align={side === "right" ? "end" : "start"}>
      <DropdownMenuItem onClick={onSettings}><Settings aria-hidden="true" />设置</DropdownMenuItem>
      <DropdownMenuItem onClick={logout}><LogOut aria-hidden="true" />退出登录</DropdownMenuItem>
    </DropdownMenuContent>
  </DropdownMenu>
}
