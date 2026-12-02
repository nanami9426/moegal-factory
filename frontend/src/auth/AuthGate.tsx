import { useCallback, useEffect, useRef, useState, type ReactNode } from "react"
import { AuthForm } from "./AuthForm"
import { Session, type Account } from "./session"
import "./auth.css"

export function AuthGate({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<Account | null | undefined>(undefined)
  const [error, setError] = useState("")
  const revision = useRef(0)
  const channel = useRef<BroadcastChannel | null>(null)

  const refresh = useCallback(async () => {
    const version = ++revision.current
    try {
      const res = await fetch("/auth/me", { cache: "no-store" })
      if (!res.ok && res.status !== 401) throw new Error()
      const next: Account | null = res.ok ? await res.json() : null
      if (revision.current === version) { setUser(next); setError("") }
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
    if (broadcast) broadcast.onmessage = () => { setUser(undefined); recheck() }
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
  }, [refresh])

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
  return <Session.Provider key={user.id} value={{ user, request, logout }}>
    {error && <div className="auth-error" role="alert">{error}</div>}
    {children}
  </Session.Provider>
}

