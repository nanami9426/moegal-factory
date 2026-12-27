import { useState, type FormEvent } from "react"
import { Link } from "react-router"
import type { ApiClient } from "@/api/client"
import { Monogram } from "../components/monogram"
import type { Account } from "./session"

export function AuthForm({ api, onLogin, back }: {
  api: ApiClient
  onLogin: (user: Account) => void
  back: boolean
}) {
  const [register, setRegister] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const [name, setName] = useState("")
  const [password, setPassword] = useState("")

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (busy) return
    setBusy(true)
    setError("")
    try {
      const response = await api.request(register ? "/auth/register" : "/auth/login", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username: name.trim(), password }),
      })
      const result = await response.json()
      if (response.ok) onLogin(result)
      else setError(typeof result.detail === "string" ? result.detail : "请检查用户名和密码。")
    } catch {
      setError("暂时无法连接服务，请重试。")
    } finally {
      setBusy(false)
    }
  }

  return <main className="auth-page"><section className="auth-card">
    <div className="brand"><Monogram size="brand" /><span>Moegal</span></div>
    <h1>{api.source === "cloud" ? (register ? "创建云端账号" : "登录云端") : register ? "创建账号" : "登录"}</h1>
    <form onSubmit={submit}>
      <label>用户名<input autoComplete="username" required maxLength={64} value={name}
        onChange={event => setName(event.target.value)} /></label>
      <label>密码<input type="password" autoComplete={register ? "new-password" : "current-password"}
        required minLength={register ? 8 : 1} maxLength={256} value={password}
        onChange={event => setPassword(event.target.value)} /></label>
      {register && <small>使用至少 8 个字符。</small>}
      {error && <p role="alert">{error}</p>}
      <button className="auth-submit" disabled={busy || !name.trim()}>{register ? "注册并登录" : "登录"}</button>
    </form>
    <button type="button" className="auth-switch" disabled={busy} onClick={() => {
      setRegister(!register); setError(""); setPassword("")
    }}>{register ? "已有账号，去登录" : "创建账号"}</button>
    {back && <Link className="auth-back" to="/local">返回本机工作台</Link>}
  </section></main>
}
