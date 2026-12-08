import { LogOut } from "lucide-react"
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu"
import { useAccount } from "./session"

export function AccountMenu({ side }: { side: "right" | "top" }) {
  const { user, logout } = useAccount()
  const label = `账号菜单（${user.username}）`

  return <DropdownMenu modal={false}>
    <DropdownMenuTrigger className="rail-icon account-avatar" aria-label={label} title={label}>
      <img src="/avatars/default.svg" width={28} height={28} alt="" />
    </DropdownMenuTrigger>
    <DropdownMenuContent side={side} align={side === "right" ? "end" : "start"}>
      <DropdownMenuItem onClick={logout}><LogOut aria-hidden="true" />退出登录</DropdownMenuItem>
    </DropdownMenuContent>
  </DropdownMenu>
}
