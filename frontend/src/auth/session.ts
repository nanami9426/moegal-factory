import { createContext, useContext } from "react"

export const DEFAULT_AVATAR_URL = "/avatars/default.svg"

export interface Account {
  id: string
  username: string
}

export const Session = createContext<{
  user: Account
  request: typeof fetch
  logout: () => Promise<void>
} | null>(null)

export function useAccount() {
  const value = useContext(Session)
  if (!value) throw new Error("登录后才能打开页面。")
  return value
}
