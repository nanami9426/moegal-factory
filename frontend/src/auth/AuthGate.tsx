import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react"
import { AuthForm } from "./AuthForm"
import { Link, useLocation, useNavigate } from "react-router"
import { Connections, Session, type Account, type AccountSession, type LoginReason } from "./session"
import { createClient, readRuntime, type Runtime, type Source } from "@/api/client"
import { clearOtherCloudAccounts } from "@/chat/tab-state"
import type { Effort } from "@/models/effort"
import "./auth.css"

function useIdentity(source: Source, enabled: boolean, renewLocal?: () => Promise<void>) {
  const guest = useMemo(() => createClient(source), [source])
  const [user, setUser] = useState<Account | null | undefined>(undefined)
  const [error, setError] = useState("")
  const revision = useRef(0)
  const avatarRevision = useRef(0)
  const visibilityRevision = useRef(0)
  const effortRevision = useRef(0)
  const channel = useRef<BroadcastChannel | null>(null)

  const applyAvatar = useCallback((id: string, avatarVersion: string | null) => {
    avatarRevision.current++
    setUser(current => current?.id === id ? { ...current, avatar_version: avatarVersion } : current)
  }, [])

  const applyVisibility = useCallback((id: string, hidden: string[]) => {
    visibilityRevision.current++
    setUser(current => current?.id === id ? { ...current, hidden_model_ids: hidden } : current)
  }, [])

  const applyEffort = useCallback((id: string, model: string, effort: Effort | null) => {
    effortRevision.current++
    setUser(current => {
      if (!current || current.id !== id) return current
      const choices = { ...current.model_efforts }
      if (effort === null) delete choices[model]
      else choices[model] = effort
      return { ...current, model_efforts: choices }
    })
  }, [])

  const refresh = useCallback(async () => {
    if (!enabled) return
    const version = ++revision.current
    const avatarAtStart = avatarRevision.current
    const visibilityAtStart = visibilityRevision.current
    const effortAtStart = effortRevision.current
    try {
      const signal = AbortSignal.timeout(8000)
      let res = source === "local"
        ? await guest.request("/auth/local-session", { method: "POST", headers: { "X-Moegal-Local": "1" }, signal })
        : await guest.request("/auth/me", { cache: "no-store", signal })
      if (source === "local" && !res.ok) throw new Error()
      if (renewLocal && res.status === 401 && res.headers.get("X-Moegal-Login") === "local") {
        await renewLocal()
        res = await guest.request("/auth/me", { cache: "no-store", signal })
      }
      if (!res.ok && res.status !== 401) throw new Error()
      const next: Account | null = res.ok ? await res.json() : null
      if (revision.current !== version) return
      // 窗口聚焦时发出的查询可能晚于保存回执到达，分别保护已更新的字段。
      const keepAvatar = avatarAtStart !== avatarRevision.current
      const keepVisibility = visibilityAtStart !== visibilityRevision.current
      const keepEffort = effortAtStart !== effortRevision.current
      setUser(current => current && current.id === next?.id ? {
        ...next,
        avatar_version: keepAvatar ? current.avatar_version : next.avatar_version,
        hidden_model_ids: keepVisibility ? current.hidden_model_ids : next.hidden_model_ids,
        model_efforts: keepEffort ? current.model_efforts : next.model_efforts,
      } : next)
      setError("")
    } catch {
      if (revision.current === version) {
        setUser(undefined)
        setError(source === "cloud" ? "暂时无法连接云端。" : "暂时无法确认登录状态。")
      }
    }
  }, [source, enabled, guest, renewLocal])

  useEffect(() => {
    if (!enabled) return
    const recheck = () => { void refresh() }
    const broadcast = typeof BroadcastChannel === "undefined" ? null : new BroadcastChannel(source === "legacy" ? "moegal.auth" : "moegal.auth." + source)
    channel.current = broadcast
    if (broadcast) broadcast.onmessage = event => {
      // 同步当前账号的设置，保留其他标签页中的聊天。
      const message = event.data
      if (message?.type === "avatar") applyAvatar(message.id, message.version)
      else if (message?.type === "visibility") applyVisibility(message.id, message.hidden)
      else if (message?.type === "effort") applyEffort(message.id, message.model, message.effort)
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
  }, [applyAvatar, applyVisibility, applyEffort, refresh, source, enabled])

  function changeUser(next: Account | null) {
    revision.current++
    setError("")
    setUser(next)
    channel.current?.postMessage("changed")
  }

  const userId = user?.id
  const scope = source === "legacy" ? userId ?? "" : source + "." + userId
  useEffect(() => {
    // 离线期间无从判断账号是否变化，保留原草稿，等待服务重新确认。
    if (source === "cloud" && user !== undefined) clearOtherCloudAccounts(user ? scope : undefined)
  }, [source, scope, user])

  const api = useMemo(() => createClient(source, userId, local => {
    if (local && renewLocal) void renewLocal()
    else void refresh()
  }), [source, userId, refresh, renewLocal])
  const request = api.request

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

  async function updateModelEffort(model: string, effort: Effort | null): Promise<void> {
    const response = await request("/auth/model-effort", {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ model, reasoning_effort: effort }),
    })
    if (!response.ok || !userId) throw new Error("思考强度保存失败")
    const updated = await response.json()
    if (updated.model !== model || updated.reasoning_effort !== effort) throw new Error("思考强度响应无效")
    applyEffort(userId, model, effort)
    channel.current?.postMessage({ type: "effort", id: userId, model, effort })
  }

  async function logout() {
    try {
      const result = await request("/auth/logout", { method: "POST" })
      if (result.status === 401) { void refresh(); return }
      if (!result.ok) throw new Error()
      changeUser(null)
    } catch {
      setError("退出失败，请重试。")
    }
  }

  const session: AccountSession | null = user ? {
    source, scope, api, user, request, logout, updateAvatar, updateModelVisibility, updateModelEffort,
  } : null
  return { session, user, error, refresh, guest, changeUser }
}

function Accounts({ runtime, children }: { runtime: Runtime; children: ReactNode }) {
  const primary = useIdentity(runtime.mode, true)
  const dual = runtime.mode === "local" && runtime.cloud_configured
  const remote = useIdentity("cloud", dual && !!primary.session, primary.refresh)
  const location = useLocation()
  const navigate = useNavigate()
  const [login, requestLogin] = useState<LoginReason | null>(null)
  const cloudState = !dual ? "unconfigured" : remote.session ? "online" : remote.error ? "offline"
    : remote.user === undefined ? "loading" : "guest"
  const [defaultSource, setDefaultSource] = useState<Source>(() => {
    try {
      if (dual && localStorage.getItem("moegal.default-source") === "cloud") return "cloud"
    } catch { /* 浏览器可能禁用了站点存储。 */ }
    return runtime.mode
  })
  // 首页和设置共用一个偏好。切换项目或打开历史记录只改变当前记录，不改这里的值。
  const setDefault = useCallback((source: Source) => {
    setDefaultSource(source)
    try { localStorage.setItem("moegal.default-source", source) } catch { /* 本窗口仍可选择。 */ }
  }, [])
  useEffect(() => {
    if (!dual) return
    function sync(event: StorageEvent) {
      if (event.key === "moegal.default-source") setDefaultSource(event.newValue === "cloud" ? "cloud" : "local")
    }
    window.addEventListener("storage", sync)
    return () => window.removeEventListener("storage", sync)
  }, [dual])

  useEffect(() => {
    if (remote.user) requestLogin(null)
    if (dual && remote.user === null && defaultSource === "cloud") setDefault("local")
  }, [dual, remote.user, defaultSource, setDefault])

  const owner: string | undefined = location.state?.accountScope
  const secondary = dual && (owner ? owner.startsWith("cloud.") : defaultSource === "cloud" && remote.user !== null)
  const current = secondary ? remote : primary
  const active = current.guest.source
  const waiting = !primary.session ? primary : current
  if (waiting.user === undefined) {
    return <main className="auth-page" role="status"><section>
      {waiting.error ? <>{waiting.error} <button onClick={waiting.refresh}>重试</button></> : "正在确认登录状态…"}
      {secondary && <Link className="auth-back" to="/" onClick={() => setDefault("local")}>返回首页</Link>}
    </section></main>
  }
  if (!primary.session || !current.session) {
    return <AuthForm key={active} api={current.guest} onLogin={current.changeUser} back={secondary} />
  }
  if (owner && owner !== current.session.scope) {
    return <main className="auth-page"><section>此记录属于其他账号。<Link className="auth-back" to="/">返回首页</Link></section></main>
  }
  return <Connections.Provider value={{
    primary: primary.session, secondary: dual ? remote.session : null, active, cloudState,
    refreshCloud: remote.refresh, requestLogin, defaultSource, setDefault,
  }}>
    <Session.Provider value={current.session}>
      {(current.error || remote.error && remote.session) &&
        <div className="auth-error" role="alert">{current.error || remote.error}</div>}
      {children}
    </Session.Provider>
    {login && dual && !remote.session && <AuthForm api={remote.guest}
      prompt={{ reason: login, close: () => requestLogin(null) }}
      onLogin={user => {
        remote.changeUser(user)
        requestLogin(null)
        if (login === "chat" || login === "preference") setDefault("cloud")
        if (login === "chat" && location.pathname !== "/") void navigate("/")
      }} />}
  </Connections.Provider>
}

/** 先确定入口，再独立恢复两端的身份。云端不可达时本机无需等待。 */
export function AuthGate({ children }: { children: ReactNode }) {
  const [runtime, setRuntime] = useState<Runtime>()
  const [failed, setFailed] = useState(false)
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    const ctl = new AbortController()
    setFailed(false)
    void readRuntime(AbortSignal.any([ctl.signal, AbortSignal.timeout(8000)])).then(value => {
      if (!ctl.signal.aborted) setRuntime(value)
    }).catch(() => { if (!ctl.signal.aborted) setFailed(true) })
    return () => ctl.abort()
  }, [attempt])
  if (!runtime) return <main className="auth-page" role="status">
    {failed ? <section>暂时无法连接工作台。 <button onClick={() => setAttempt(v => v + 1)}>重试</button></section> : "正在打开工作台…"}
  </main>
  return <Accounts runtime={runtime}>{children}</Accounts>
}
