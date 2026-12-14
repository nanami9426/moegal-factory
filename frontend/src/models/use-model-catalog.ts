import { useAccount } from "@/auth/session"
import { createContext, useCallback, useEffect, useMemo, useRef, useState } from "react"
import { isEffort, isEffortOptions, type Effort, type EffortOptions } from "./effort"

export interface ModelOption {
  id: string
  name: string
  context_window?: number | null
  supports_images?: boolean
  provider_id?: string | null
  provider_name?: string | null
  effort?: EffortOptions
  reasoning_effort?: Effort
}

export function supportsImages(model?: ModelOption | null) {
  return !!model && model.supports_images !== false
}

interface Catalog {
  default_model: string | null
  models: ModelOption[]
  unavailable_providers?: string[]
}

export interface ModelGroup {
  key: string
  name: string
  models: ModelOption[]
}

export function modelLabel(model: ModelOption): string {
  // 旧快照可能只有完整 ID。只去掉目录添加的前缀，保留模型名本身的品牌文字。
  const split = model.id.indexOf("::")
  if (split > 0 && model.name === model.id) return model.id.slice(split + 2)
  const provider = model.provider_name ?? model.provider_id ?? (split > 0 ? model.id.slice(0, split) : "")
  const prefix = `${provider} · `
  return provider && model.name.slice(0, prefix.length).toLowerCase() === prefix.toLowerCase()
    ? model.name.slice(prefix.length) : model.name
}

export const ChatModelLabel = createContext(modelLabel)

/** 同名模型按菜单顺序编号。只为显示生成后缀，保留提交和历史记录中的完整 ID。 */
function chatLabels(options: ModelOption[]): typeof modelLabel {
  const counts = new Map<string, number>()
  const positions = new Map<string, number>()
  for (const option of options) {
    const name = modelLabel(option)
    const position = (counts.get(name) ?? 0) + 1
    counts.set(name, position)
    positions.set(option.id, position)
  }
  return model => {
    const name = modelLabel(model)
    const position = positions.get(model.id)
    return position && (counts.get(name) ?? 0) > 1 ? `${name} (${position})` : name
  }
}

/** 设置列表、聊天菜单和自动切换共用相同的供应商顺序。 */
function groupModels(options: ModelOption[]): ModelGroup[] {
  const groups = new Map<string, ModelGroup>()
  for (const model of options) {
    const key = model.provider_id ?? model.provider_name ?? "legacy"
    const group: ModelGroup = groups.get(key) ?? { key, name: model.provider_name || "选择模型", models: [] }
    group.models.push(model)
    groups.set(key, group)
  }
  const priority = (name: string) => name.toLowerCase() === "openai" ? 0 : name.toLowerCase() === "deepseek" ? 1 : 2
  return [...groups.values()].sort((a, b) => priority(a.name) - priority(b.name))
}

export function isModelOption(value: unknown): value is ModelOption {
  return value !== null && typeof value === "object"
    && "id" in value && typeof value.id === "string" && !!value.id
    && "name" in value && typeof value.name === "string" && !!value.name
    && (!("provider_id" in value) || value.provider_id == null || typeof value.provider_id === "string")
    && (!("provider_name" in value) || value.provider_name == null || typeof value.provider_name === "string")
    && (!("supports_images" in value) || typeof value.supports_images === "boolean")
    && (!("effort" in value) || value.effort === undefined || isEffortOptions(value.effort))
    && (!("reasoning_effort" in value) || value.reasoning_effort === undefined || isEffort(value.reasoning_effort))
    && (!("context_window" in value) || value.context_window == null
      || (Number.isSafeInteger(value.context_window) && Number(value.context_window) > 0))
}

export function useModelCatalog() {
  const { user, request: accountFetch } = useAccount()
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
      if (!controller.signal.aborted) setCatalog(data)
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
  const groups = useMemo(() => groupModels(catalog?.models ?? []), [catalog])
  const visibleModels = useMemo(() => {
    const hidden = new Set(user.hidden_model_ids)
    return groups.flatMap(group => group.models.filter(model => !hidden.has(model.id)))
  }, [groups, user.hidden_model_ids])
  const chatLabel = useMemo(() => chatLabels(visibleModels), [visibleModels])
  const offline = loading ? [] : catalog?.unavailable_providers ?? []
  return {
    catalog, groups, visibleModels, chatLabel, loading, refresh,
    error: error || (offline.length ? "部分模型暂时不可用。" : ""),
    settingsError: error || (offline.length ? `部分供应商暂时不可用：${offline.join("、")}。` : ""),
  }
}
