import { sourceNames, type ApiClient, type Source } from "@/api/client"
import { createContext, useContext } from "react"
import type { Effort } from "@/models/effort"

export const DEFAULT_AVATAR_URL = "/avatars/default.svg"

export const executionNames = { sandbox: "云端沙箱", windows: sourceNames.local }
export type ExecutionEnvironment = keyof typeof executionNames

export interface Account {
  id: string
  username: string
  avatar_version?: string | null
  hidden_model_ids?: string[]
  model_efforts?: Record<string, Effort>
}

export interface AccountSession {
  source: Source
  scope: string
  api: ApiClient
  user: Account
  request: typeof fetch
  updateAvatar: (png: Blob | null) => Promise<void>
  updateModelVisibility: (hidden: string[]) => Promise<void>
  updateModelEffort: (model: string, effort: Effort | null) => Promise<void>
  logout: () => Promise<void>
}

export const Session = createContext<AccountSession | null>(null)

export type LoginReason = "account" | "chat" | "project" | "link" | "preference"

export const Connections = createContext<{
  primary: AccountSession
  secondary: AccountSession | null
  active: Source
  cloudState: "unconfigured" | "loading" | "offline" | "guest" | "online"
  refreshCloud: () => Promise<void>
  requestLogin: (reason: LoginReason) => void
  defaultSource: Source
  setDefault: (source: Source) => void
} | null>(null)

export function useConnections() {
  const value = useContext(Connections)
  if (!value) throw new Error("服务尚未初始化。")
  return value
}

export function useAccount() {
  const value = useContext(Session)
  if (!value) throw new Error("登录后才能打开页面。")
  return value
}
