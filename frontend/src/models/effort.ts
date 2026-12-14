import type { ModelOption } from "./use-model-catalog"

export const effortLabels = {
  none: "关闭", minimal: "极低", low: "低", medium: "中", high: "高", xhigh: "超高", max: "最高",
} as const

export type Effort = keyof typeof effortLabels
export interface EffortOptions {
  supported_levels: Effort[]
  default_level?: Effort | null
  can_disable: boolean
}

export function isEffort(value: unknown): value is Effort {
  return typeof value === "string" && Object.hasOwn(effortLabels, value)
}

export function isEffortOptions(value: unknown): value is EffortOptions {
  return !!value && typeof value === "object"
    && "supported_levels" in value && Array.isArray(value.supported_levels)
    && value.supported_levels.every(level => isEffort(level) && level !== "none")
    && "can_disable" in value && typeof value.can_disable === "boolean"
    && (!("default_level" in value) || value.default_level == null || isEffort(value.default_level))
}

export function supportsEffort(options: EffortOptions | undefined, level: Effort): boolean {
  return !!options && (level === "none" ? options.can_disable : options.supported_levels.includes(level))
}

export function defaultEffortLabel(options: EffortOptions): string {
  return options.default_level ? `默认（${effortLabels[options.default_level]}）` : "默认"
}

/** 使用提交快照显示当时的选择，旧记录没有档位信息时只显示模型名。 */
export function replyModelLabel(model: ModelOption, name: string): string {
  const label = model.reasoning_effort ? effortLabels[model.reasoning_effort]
    : model.effort ? defaultEffortLabel(model.effort) : null
  return label ? `${name} · ${label}` : name
}
