import { useAccount } from "@/auth/session"
import { useCallback, useEffect, useRef, useState } from "react"

export interface ModelOption {
  id: string
  name: string
  context_window?: number | null
  supports_images?: boolean
  provider_id?: string | null
  provider_name?: string | null
}

export function supportsImages(model?: ModelOption | null) {
  return !!model && model.supports_images !== false
}

interface Catalog {
  default_model: string | null
  models: ModelOption[]
  unavailable_providers?: string[]
}

export function isModelOption(value: unknown): value is ModelOption {
  return value !== null && typeof value === "object"
    && "id" in value && typeof value.id === "string" && !!value.id
    && "name" in value && typeof value.name === "string" && !!value.name
    && (!("provider_id" in value) || value.provider_id == null || typeof value.provider_id === "string")
    && (!("provider_name" in value) || value.provider_name == null || typeof value.provider_name === "string")
    && (!("supports_images" in value) || typeof value.supports_images === "boolean")
    && (!("context_window" in value) || value.context_window == null
      || (Number.isSafeInteger(value.context_window) && Number(value.context_window) > 0))
}

export function useModelCatalog() {
  const { request: accountFetch } = useAccount()
  const [catalog, setCatalog] = useState<Catalog | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState("")
  const active = useRef<AbortController | null>(null)

  const refresh = useCallback(async () => {
    if (active.current) return
    const controller = new AbortController()
    active.current = controller
    setLoading(true)
    setError("")
    try {
      const response = await accountFetch("/models", { signal: controller.signal, cache: "no-store" })
      if (!response.ok) throw new Error("Model catalog unavailable")
      const data = await response.json()
      if (!Array.isArray(data?.models) || !data.models.every(isModelOption)
        || (data.unavailable_providers !== undefined && (!Array.isArray(data.unavailable_providers)
          || !data.unavailable_providers.every((name: unknown) => typeof name === "string")))
        || !(data.default_model === null || data.models.some((m: ModelOption) => m.id === data.default_model))) {
        throw new Error("Invalid model catalog")
      }
      if (!controller.signal.aborted) {
        setCatalog(data)
        if (data.unavailable_providers?.length) setError(`部分供应商暂时不可用：${data.unavailable_providers.join("、")}。`)
      }
    } catch {
      if (!controller.signal.aborted) setError("暂时无法获取模型列表。")
    } finally {
      if (active.current === controller) {
        active.current = null
        setLoading(false)
      }
    }
  }, [accountFetch])

  useEffect(() => {
    void refresh()
    return () => {
      active.current?.abort()
      active.current = null
    }
  }, [refresh])
  return { catalog, loading, error, refresh }
}
