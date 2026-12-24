import { useCallback, useEffect, useRef, useState } from "react"
import { useAccount, type ExecutionEnvironment } from "./session"

interface EnvironmentStatus {
  environment: ExecutionEnvironment
  windows_available: boolean
  sandbox_available: boolean
}

const endpoint = "/auth/execution-environment"

async function readStatus(response: Response): Promise<EnvironmentStatus> {
  if (!response.ok) throw new Error()
  const value = await response.json()
  if ((value?.environment !== "windows" && value?.environment !== "sandbox") ||
      typeof value.windows_available !== "boolean" || typeof value.sandbox_available !== "boolean") {
    throw new Error("执行环境响应无效")
  }
  return value
}

/** 在聊天与设置间共用账号偏好。执行任务所用的环境仍由服务端随提问保存。 */
export function useExecutionEnvironment() {
  const { request, user } = useAccount()
  const [status, setStatus] = useState<EnvironmentStatus | null>(null)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState("")
  const query = useRef<AbortController | null>(null)
  const pending = useRef(false)
  const channel = useRef<BroadcastChannel | null>(null)

  const refresh = useCallback(async () => {
    if (pending.current) return
    query.current?.abort()
    const controller = new AbortController()
    query.current = controller
    try {
      const next = await readStatus(await request(endpoint, { cache: "no-store", signal: controller.signal }))
      if (!controller.signal.aborted) {
        setStatus(next)
        setError("")
      }
    } catch {
      if (!controller.signal.aborted) setError("暂时无法确认执行环境。")
    }
  }, [request])

  useEffect(() => {
    const broadcast = typeof BroadcastChannel === "undefined" ? null : new BroadcastChannel("moegal.execution")
    channel.current = broadcast
    if (broadcast) broadcast.onmessage = event => {
      if (event.data === user.id) void refresh()
    }
    window.addEventListener("focus", refresh)
    void refresh()
    return () => {
      query.current?.abort()
      broadcast?.close()
      channel.current = null
      window.removeEventListener("focus", refresh)
    }
  }, [refresh, user.id])

  async function select(environment: ExecutionEnvironment) {
    if (pending.current || environment === status?.environment) return
    // 先前的查询即使晚于保存回执返回，也不能把选择改回去。
    query.current?.abort()
    pending.current = true
    setSaving(true)
    setError("")
    try {
      const next = await readStatus(await request(endpoint, {
        method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ environment }),
      }))
      if (next.environment !== environment) throw new Error()
      setStatus(next)
      channel.current?.postMessage(user.id)
    } catch {
      setError("未能确认保存结果，请重新读取执行环境。")
    } finally {
      pending.current = false
      setSaving(false)
    }
  }
  return { status, saving, error, refresh, select }
}
