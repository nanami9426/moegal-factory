import { ChevronDown } from "lucide-react"
import { Fragment } from "react"
import type { ModelOption } from "@/models/use-model-catalog"
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuGroup, DropdownMenuLabel,
  DropdownMenuRadioGroup, DropdownMenuRadioItem, DropdownMenuSeparator, DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { InputGroupButton } from "@/components/ui/input-group"

interface ModelSelectorProps {
  options: ModelOption[]
  selected?: ModelOption
  loading: boolean
  disabled: boolean
  onRefresh: () => void
  onSelect: (id: string) => void
}

export function ModelSelector({ options, selected, loading, disabled, onRefresh, onSelect }: ModelSelectorProps) {
  const label = selected?.name ?? (loading ? "正在获取模型…" : "选择模型")
  const groups = new Map<string, { name: string; models: ModelOption[] }>()
  for (const model of options) {
    const key = model.provider_id ?? model.provider_name ?? "legacy"
    const group = groups.get(key) ?? { name: model.provider_name || "选择模型", models: [] }
    group.models.push(model)
    groups.set(key, group)
  }
  const priority = (name: string) => name.toLowerCase() === "openai" ? 0 : name.toLowerCase() === "deepseek" ? 1 : 2
  const sortedGroups = [...groups].sort(([, a], [, b]) => priority(a.name) - priority(b.name))
  return (
    <DropdownMenu onOpenChange={open => { if (open) onRefresh() }}>
      <DropdownMenuTrigger
        disabled={disabled}
        aria-label={selected ? `选择模型，当前为 ${selected.name}` : "选择模型"}
        render={<InputGroupButton size="sm" className="composer-picker" />}
      >
        <span>{label}</span>
        <ChevronDown aria-hidden="true" />
      </DropdownMenuTrigger>
      <DropdownMenuContent className="model-menu" side="top" sideOffset={6} align="start">
        <DropdownMenuRadioGroup value={selected?.id ?? ""} onValueChange={onSelect}>
          {sortedGroups.map(([key, group], index) => (
            <Fragment key={key}>
              {index > 0 && <DropdownMenuSeparator />}
              <DropdownMenuGroup>
                <DropdownMenuLabel className="model-provider-label">{group.name}</DropdownMenuLabel>
                {group.models.map(model => {
                  const prefix = `${group.name} · `
                  const name = model.provider_id && model.name.startsWith(prefix) ? model.name.slice(prefix.length) : model.name
                  return (
                    <DropdownMenuRadioItem key={model.id} value={model.id} closeOnClick>
                      {name}
                    </DropdownMenuRadioItem>
                  )
                })}
              </DropdownMenuGroup>
            </Fragment>
          ))}
        </DropdownMenuRadioGroup>
        {!options.length && <p className="menu-status" role="status">{loading ? "正在获取模型…" : "暂无可选模型"}</p>}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
