import { createContext, useContext } from "react"

export const DEFAULT_AVATAR_URL = "/avatars/default.svg"

export interface Account {
  id: string
  username: string
  avatar_version?: string | null
  hidden_model_ids?: string[]
}

export const Session = createContext<{
  user: Account
  request: typeof fetch
  updateAvatar: (png: Blob | null) => Promise<void>
  updateModelVisibility: (hidden: string[]) => Promise<void>
  logout: () => Promise<void>
} | null>(null)

export function useAccount() {
  const value = useContext(Session)
  if (!value) throw new Error("登录后才能打开页面。")
  return value
}
