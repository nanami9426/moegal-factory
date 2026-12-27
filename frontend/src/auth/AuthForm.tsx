import { useState, type FormEvent } from "react"
import { Dialog } from "@base-ui/react/dialog"
import { Link } from "react-router"
import type { ApiClient } from "@/api/client"
import { Monogram } from "../components/monogram"
import type { Account, LoginReason } from "./session"

export function AuthForm({ api, onLogin, back, prompt }: {
  api: ApiClient
  onLogin: (user: Account) => void
  back?: boolean
  prompt?: { reason: LoginReason; close: () => void }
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

  const title = api.source === "cloud" ? (register ? "创建云端账号" : "登录云端") : register ? "创建账号" : "登录"
  const fields = <>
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
  </>
  if (prompt) {
    const text = {
      account: "登录后可在聊天输入框中选择云端聊天和项目。",
      chat: "登录后才能使用云端聊天。",
      preference: "登录后才能将云端设为默认位置。",
      project: "登录后才能使用云端项目。",
      link: "登录后才能查看云端聊天和项目。",
    }[prompt.reason]
    return <Dialog.Root open onOpenChange={open => { if (!open && !busy) prompt.close() }}>
      <Dialog.Portal>
        <Dialog.Backdrop className="modal-backdrop cloud-login-backdrop" />
        <Dialog.Popup className="modal-card auth-card cloud-login">
          <Dialog.Title>{title}</Dialog.Title>
          <Dialog.Description>{text}</Dialog.Description>
          {fields}
          <Dialog.Close disabled={busy} className="auth-switch">取消</Dialog.Close>
        </Dialog.Popup>
      </Dialog.Portal>
    </Dialog.Root>
  }
  return <main className="auth-page"><section className="auth-card">
    <div className="brand"><Monogram size="brand" /><span>Moegal</span></div>
    <h1>{title}</h1>
    {fields}
    {back && <Link className="auth-back" to="/">返回首页</Link>}
  </section></main>
}
