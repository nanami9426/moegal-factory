import { useCallback, useEffect, useRef, useState, type ReactNode } from "react"
import { AuthForm } from "./AuthForm"
import { Session, type Account } from "./session"
import "./auth.css"

export function AuthGate({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<Account | null | undefined>(undefined)
  const [error, setError] = useState("")
  const revision = useRef(0)
  const avatarRevision = useRef(0)
  const visibilityRevision = useRef(0)
  const channel = useRef<BroadcastChannel | null>(null)

  const applyAvatar = useCallback((id: string, avatarVersion: string | null) => {
    avatarRevision.current++
    setUser(current => current?.id === id ? { ...current, avatar_version: avatarVersion } : current)
  }, [])

  const applyVisibility = useCallback((id: string, hidden: string[]) => {
    visibilityRevision.current++
    setUser(current => current?.id === id ? { ...current, hidden_model_ids: hidden } : current)
  }, [])

  const refresh = useCallback(async () => {
    const version = ++revision.current
    const avatarAtStart = avatarRevision.current
    const visibilityAtStart = visibilityRevision.current
    try {
      const res = await fetch("/auth/me", { cache: "no-store" })
      if (!res.ok && res.status !== 401) throw new Error()
      const next: Account | null = res.ok ? await res.json() : null
      if (revision.current !== version) return
      // 窗口聚焦时发出的查询可能晚于保存回执到达，分别保护已更新的字段。
      const keepAvatar = avatarAtStart !== avatarRevision.current
      const keepVisibility = visibilityAtStart !== visibilityRevision.current
      setUser(current => current && current.id === next?.id ? {
        ...next,
        avatar_version: keepAvatar ? current.avatar_version : next.avatar_version,
        hidden_model_ids: keepVisibility ? current.hidden_model_ids : next.hidden_model_ids,
      } : next)
      setError("")
    } catch {
      if (revision.current === version) {
        setUser(undefined)
        setError("暂时无法确认登录状态。")
      }
    }
  }, [])

  useEffect(() => {
    const recheck = () => { void refresh() }
    const broadcast = typeof BroadcastChannel === "undefined" ? null : new BroadcastChannel("moegal.auth")
    channel.current = broadcast
    if (broadcast) broadcast.onmessage = event => {
      // 同步当前账号的设置，保留其他标签页中的聊天。
      const message = event.data
      if (message?.type === "avatar") applyAvatar(message.id, message.version)
      else if (message?.type === "visibility") applyVisibility(message.id, message.hidden)
      else { setUser(undefined); recheck() }
    }
    window.addEventListener("focus", recheck)
    window.addEventListener("pageshow", recheck)
    recheck()
    return () => {
      revision.current++
      broadcast?.close()
      channel.current = null
      window.removeEventListener("focus", recheck)
      window.removeEventListener("pageshow", recheck)
    }
  }, [applyAvatar, applyVisibility, refresh])

  function changeUser(next: Account | null) {
    revision.current++
    setError("")
    setUser(next)
    channel.current?.postMessage("changed")
  }

  const userId = user?.id
  const request: typeof fetch = useCallback(async (input, init) => {
    const headers = new Headers(init?.headers)
    if (userId) headers.set("X-Moegal-User", userId)
    const response = await fetch(input, { ...init, headers })
    if (response.status === 401) void refresh()
    return response
  }, [refresh, userId])

  async function updateAvatar(png: Blob | null): Promise<void> {
    const response = await request("/auth/avatar", png
      ? { method: "PUT", body: png, headers: { "Content-Type": "image/png" } }
      : { method: "DELETE" })
    if (!response.ok) throw new Error("头像更新失败")
    const updated: Account = await response.json()
    const version = updated.avatar_version ?? null
    applyAvatar(updated.id, version)
    channel.current?.postMessage({ type: "avatar", id: updated.id, version })
  }

  async function updateModelVisibility(hidden: string[]): Promise<void> {
    const response = await request("/auth/model-visibility", {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ hidden_model_ids: hidden }),
    })
    if (!response.ok) throw new Error("模型设置保存失败")
    const updated: Account = await response.json()
    if (updated.id !== userId || !Array.isArray(updated.hidden_model_ids)) throw new Error("模型设置响应无效")
    applyVisibility(updated.id, updated.hidden_model_ids)
    channel.current?.postMessage({ type: "visibility", id: updated.id, hidden: updated.hidden_model_ids })
  }

  async function logout() {
    try {
      const result = await request("/auth/logout", { method: "POST" })
      if (result.status === 401) return
      if (!result.ok) throw new Error()
      changeUser(null)
    } catch {
      setError("退出失败，请重试。")
    }
  }

  if (user === undefined) return <main className="auth-page" role="status">{error
    ? <div>{error} <button onClick={refresh}>重试</button></div> : "正在确认登录状态…"}</main>
  if (!user) return <AuthForm onLogin={changeUser} />
  return <Session.Provider key={user.id} value={{ user, request, logout, updateAvatar, updateModelVisibility }}>
    {error && <div className="auth-error" role="alert">{error}</div>}
    {children}
  </Session.Provider>
}
