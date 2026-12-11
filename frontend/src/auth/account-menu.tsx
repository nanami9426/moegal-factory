import { LogOut, UserRound } from "lucide-react"
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu"
import { DEFAULT_AVATAR_URL, useAccount } from "./session"

export function AccountMenu({ side, onProfile }: { side: "right" | "top"; onProfile: () => void }) {
  const { user, logout } = useAccount()
  const label = `账号菜单（${user.username}）`

  return <DropdownMenu modal={false}>
    <DropdownMenuTrigger className="rail-icon account-avatar" aria-label={label} title={label}>
      <img src={DEFAULT_AVATAR_URL} width={28} height={28} alt="" />
    </DropdownMenuTrigger>
    <DropdownMenuContent side={side} align={side === "right" ? "end" : "start"}>
      <DropdownMenuItem onClick={onProfile}><UserRound aria-hidden="true" />个人资料</DropdownMenuItem>
      <DropdownMenuItem onClick={logout}><LogOut aria-hidden="true" />退出登录</DropdownMenuItem>
    </DropdownMenuContent>
  </DropdownMenu>
}
