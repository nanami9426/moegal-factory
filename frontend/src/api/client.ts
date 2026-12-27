export type DataSource = "local" | "cloud"
export type Source = DataSource | "legacy"
export interface Runtime {
  mode: Source
  cloud_configured: boolean
}

export const sourceNames = { local: "本机", cloud: "云端", legacy: "当前服务" } as const
export const fixedLocation = { local: "windows", cloud: "sandbox", legacy: undefined } as const

export function pagePath(source: Source, path = "/"): string {
  return source === "legacy" ? path : "/" + source + (path === "/" ? "" : path)
}

export async function readRuntime(signal: AbortSignal): Promise<Runtime> {
  const response = await fetch("/auth/runtime", { cache: "no-store", signal })
  if (!response.ok) throw new Error("入口不可用")
  const data = await response.json()
  if (!["legacy", "local", "cloud"].includes(data?.mode) || typeof data.cloud_configured !== "boolean") {
    throw new Error("无法识别服务模式")
  }
  return data
}

/** 每个客户端只操作一个来源和一个账号。切换页面不会改变已发请求或重试的目的地。 */
export function createClient(source: Source, userId?: string, unauthorized?: (local: boolean) => void) {
  const prefix = source === "legacy" ? "" : "/api/" + source

  function url(path: string): string {
    if (!/^\/(auth|models|sessions|tasks|chat|workspaces|uploads)([/?]|$)/.test(path)
        || /(?:^|\/)\.\.(?:\/|$)/.test(path.split("?")[0])) throw new Error("无效的接口路径")
    return prefix + path
  }

  // 下载、头像与 EventSource 不能附带自定义请求头，用账号 ID 检测其他标签页换号。
  function link(path: string): string {
    return url(path) + (prefix && userId ? (path.includes("?") ? "&" : "?") + "as_user=" + encodeURIComponent(userId) : "")
  }

  const request: typeof fetch = async (input, init) => {
    if (typeof input !== "string") throw new Error("需要相对接口路径")
    const headers = new Headers(init?.headers)
    if (userId) headers.set("X-Moegal-User", userId)
    const response = await fetch(url(input), { ...init, headers })
    if (response.status === 401) unauthorized?.(response.headers.get("X-Moegal-Login") === "local")
    return response
  }

  return {
    source, url, link, request,
    events: (path: string) => new EventSource(link(path)),
    upload: (path: string, id: string) => {
      const req = new XMLHttpRequest()
      req.open("POST", url(path))
      if (userId) req.setRequestHeader("X-Moegal-User", userId)
      req.setRequestHeader("Idempotency-Key", id)
      req.addEventListener("load", () => {
        if (req.status === 401) unauthorized?.(req.getResponseHeader("X-Moegal-Login") === "local")
      })
      return req
    },
  }
}

export type ApiClient = ReturnType<typeof createClient>
