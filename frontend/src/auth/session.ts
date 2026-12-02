import { createContext, useContext } from "react"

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
  if (!value) throw new Error("登录后才能打开聊天。")
  return value
}

