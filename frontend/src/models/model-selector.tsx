import { ChevronDown } from "lucide-react"
import { supportsImages, type ModelOption } from "@/models/use-model-catalog"
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuGroup, DropdownMenuLabel,
  DropdownMenuRadioGroup, DropdownMenuRadioItem, DropdownMenuTrigger,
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
        <DropdownMenuGroup>
          <DropdownMenuLabel>选择模型</DropdownMenuLabel>
          <DropdownMenuRadioGroup value={selected?.id ?? ""} onValueChange={onSelect}>
            {options.map(model => (
              <DropdownMenuRadioItem key={model.id} value={model.id} closeOnClick>
                {model.name}{supportsImages(model) && <small className="vision-model-badge" aria-hidden="true">视觉</small>}
              </DropdownMenuRadioItem>
            ))}
          </DropdownMenuRadioGroup>
          {!options.length && <p className="menu-status" role="status">{loading ? "正在获取模型…" : "暂无可选模型"}</p>}
        </DropdownMenuGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
