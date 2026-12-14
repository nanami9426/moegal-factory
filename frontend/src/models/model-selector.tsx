import { useContext, useState, type ReactNode } from "react"
import { ChevronDown, ChevronLeft, ChevronRight, LoaderCircle } from "lucide-react"
import { ChatModelLabel, type ModelOption } from "./use-model-catalog"
import { isEffort, type Effort } from "./effort"
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuRadioGroup, DropdownMenuRadioItem,
  DropdownMenuSub, DropdownMenuSubContent, DropdownMenuSubTrigger, DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { InputGroupButton } from "@/components/ui/input-group"

interface ModelSelectorProps {
  models: ModelOption[]
  selected?: ModelOption
  effort?: Effort
  savingEffort: boolean
  loading: boolean
  disabled: boolean
  onRefresh: () => void
  onSelect: (id: string) => void
  onSelectEffort: (effort: Effort | null) => void
}

const levels: Record<Effort, string> = {
  none: "关闭", minimal: "Minimal", low: "Low", medium: "Medium", high: "High", xhigh: "XHigh", max: "Max",
}

interface Section {
  key: "model" | "effort"
  title: string
  value: string
  items: ReactNode
}

/** 桌面展开侧边子菜单，窄屏和触屏在原弹层内切换。两种布局共享同一组选项。 */
export function ModelSelector({
  models, selected, effort, savingEffort, loading, disabled, onRefresh, onSelect, onSelectEffort,
}: ModelSelectorProps) {
  const label = useContext(ChatModelLabel)
  const name = selected ? label(selected) : loading ? "正在获取模型…" : "选择模型"
  const [view, setView] = useState<"desktop" | "main" | Section["key"]>("desktop")
  const sections: Section[] = [{
    key: "model", title: "模型", value: name,
    items: models.length ? (
      <DropdownMenuRadioGroup aria-label="模型" value={selected?.id ?? ""} onValueChange={onSelect}>
        {models.map(model => (
          <DropdownMenuRadioItem key={model.id} value={model.id} closeOnClick>
            {label(model)}
          </DropdownMenuRadioItem>
        ))}
      </DropdownMenuRadioGroup>
    ) : <p className="menu-status" role="status">{loading ? "正在获取模型…" : "暂无可选模型"}</p>,
  }]

  const options = selected?.effort
  const choices: Effort[] = options?.can_disable ? ["none", ...options.supported_levels] : options?.supported_levels ?? []
  const defaultLevel = options?.default_level ? `（${levels[options.default_level]}）` : ""
  const strength = choices.length > 1 ? (effort ? levels[effort] : `默认${defaultLevel}`) : null
  if (strength) {
    sections.push({
      key: "effort", title: "推理等级", value: strength,
      items: (
        <DropdownMenuRadioGroup aria-label="推理等级" value={effort ?? "default"}
          onValueChange={value => onSelectEffort(isEffort(value) ? value : null)}>
          <DropdownMenuRadioItem value="default" closeOnClick>默认{defaultLevel}</DropdownMenuRadioItem>
          {choices.map(level => (
            <DropdownMenuRadioItem key={level} value={level} closeOnClick>{levels[level]}</DropdownMenuRadioItem>
          ))}
        </DropdownMenuRadioGroup>
      ),
    })
  }

  const active = sections.find(section => section.key === view)
  const summary = strength ? `${name} · ${strength}` : name
  return (
    <DropdownMenu onOpenChange={open => {
      if (!open) return
      setView(window.matchMedia("(width < 768px), (pointer: coarse)").matches ? "main" : "desktop")
      onRefresh()
    }}>
      <DropdownMenuTrigger
        disabled={disabled || savingEffort}
        title={summary}
        aria-label={selected ? `选择模型，当前为 ${name}${strength ? `，推理等级 ${strength}` : ""}` : "选择模型"}
        render={<InputGroupButton size="sm" className="composer-picker model-picker" />}
      >
        <span>{name}</span>
        {strength && <span className="picker-level"> · {effort ? strength
          : <>默认<span className="picker-default">{defaultLevel}</span></>}</span>}
        {savingEffort ? <LoaderCircle className="spinner" aria-hidden="true" /> : <ChevronDown aria-hidden="true" />}
      </DropdownMenuTrigger>
      <DropdownMenuContent className="model-menu picker-menu" side="top" sideOffset={6} align="start"
        aria-label={active?.title ?? "模型选项"}>
        {active ? (
          <>
            <DropdownMenuItem className="picker-back" closeOnClick={false} onClick={() => setView("main")}
              aria-label="返回模型选项">
              <ChevronLeft aria-hidden="true" />{active.title}
            </DropdownMenuItem>
            {active.items}
          </>
        ) : sections.map(({ key, title, value, items }) => {
          const row = <><span>{title}</span><span className="picker-value" title={value}>{value}</span></>
          return view === "desktop" ? (
            <DropdownMenuSub key={key}>
              <DropdownMenuSubTrigger className="picker-row">{row}</DropdownMenuSubTrigger>
              <DropdownMenuSubContent className="model-menu picker-options" sideOffset={5} aria-label={title}>
                {items}
              </DropdownMenuSubContent>
            </DropdownMenuSub>
          ) : (
            <DropdownMenuItem key={key} className="picker-row" closeOnClick={false} onClick={() => setView(key)}>
              {row}<ChevronRight aria-hidden="true" />
            </DropdownMenuItem>
          )
        })}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
