import { createContext, useContext } from "react"
import type { Effort } from "@/models/effort"

export const DEFAULT_AVATAR_URL = "/avatars/default.svg"

export const executionNames = { sandbox: "云端沙箱", windows: "本机 Windows" }
export type ExecutionEnvironment = keyof typeof executionNames

export interface Account {
  id: string
  username: string
  avatar_version?: string | null
  hidden_model_ids?: string[]
  model_efforts?: Record<string, Effort>
}

export const Session = createContext<{
  user: Account
  request: typeof fetch
  updateAvatar: (png: Blob | null) => Promise<void>
  updateModelVisibility: (hidden: string[]) => Promise<void>
  updateModelEffort: (model: string, effort: Effort | null) => Promise<void>
  logout: () => Promise<void>
} | null>(null)

export function useAccount() {
  const value = useContext(Session)
  if (!value) throw new Error("登录后才能打开页面。")
  return value
}
