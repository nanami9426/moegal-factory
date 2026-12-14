import { useContext, useId, useRef, useState } from "react"
import { ChatModelLabel } from "@/models/use-model-catalog"
import { Popover } from "@base-ui/react/popover"
import { Database } from "lucide-react"
import type { CompactionStats, ContextUsage } from "./session"
import "./context-usage.css"

const compact = new Intl.NumberFormat("en", { notation: "compact", maximumFractionDigits: 1 })
const integer = new Intl.NumberFormat("en")
const tokens = (count: number | null) => count === null ? "—" : integer.format(count) + " tok"

function percent(value: number) {
  return value > 0 && value < 1 ? "<1%" : Math.round(value) + "%"
}

function UsageDetails({ usage, differentModel }: { usage: ContextUsage; differentModel: boolean }) {
  const label = useContext(ChatModelLabel)
  const { input_tokens: input, output_tokens: output, cache_read_tokens: cached,
    system_tokens: system, tool_tokens: tools } = usage
  const total = input + output
  const capacity = usage.model.context_window
  const categories = [
    { kind: "system", name: "系统提示词", count: system },
    { kind: "tools", name: "工具定义", count: tools },
    { kind: "messages", name: "对话消息", count: system !== null && tools !== null ? total - system - tools : null },
  ]
  const measured = [
    ["缓存命中", cached !== null && input > 0 ? percent(100 * cached / input) : "—"],
    ["未缓存输入", tokens(cached !== null ? input - cached : null)],
    ["缓存读取", tokens(cached)],
    ["输出", tokens(output)],
  ]

  return <>
    {differentModel && <p className="usage-source">上次调用 · {label(usage.model)}</p>}
    <div className="usage-heading">
      <span>上下文已用 <strong>{capacity ? percent(100 * total / capacity) : "—"}</strong></span>
      <strong>~{compact.format(total)} / {capacity ? compact.format(capacity) : "—"}</strong>
    </div>
    <div className="usage-track" aria-hidden="true">
      {capacity && (system === null || tools === null
        ? <i style={{ width: Math.min(100, 100 * total / capacity) + "%" }} />
        : categories.map(({ kind, count }) => <i key={kind} data-kind={kind}
          style={{ width: 100 * (count ?? 0) / capacity + "%" }} />))}
    </div>
    <dl className="usage-rows" aria-label="上下文构成估算">{categories.map(({ kind, name, count }) => (
      <div key={kind}><dt><i data-kind={kind} />{name}</dt><dd>{count === null ? "—" : "~" + compact.format(count)}</dd></div>
    ))}</dl>
    <div className="usage-heading usage-total">
      <strong><Database aria-hidden="true" />Token 用量</strong><strong>{tokens(total)}</strong>
    </div>
    <dl className="usage-rows">{measured.map(([name, value]) => (
      <div key={name}><dt>{name}</dt><dd>{value}</dd></div>
    ))}</dl>
  </>
}

export function ContextUsageIndicator({ usage, lastCompaction, selectedModelId }: {
  lastCompaction?: CompactionStats | null
  usage?: ContextUsage | null
  selectedModelId?: string
}) {
  const [open, setOpen] = useState(false)
  const triggerId = useId()
  const trigger = useRef<HTMLButtonElement>(null)
  const capacity = usage?.model.context_window
  const used = usage && capacity ? 100 * (usage.input_tokens + usage.output_tokens) / capacity : null
  return <Popover.Root open={open} onOpenChange={setOpen} triggerId={triggerId} modal={false}>
    <Popover.Trigger id={triggerId} ref={trigger} type="button" className="usage-trigger" openOnHover delay={180} closeDelay={100}
      aria-label={used === null ? "上下文用量" : "上下文用量，已用 " + percent(used)}
      onFocus={event => { if (event.currentTarget.matches(":focus-visible")) setOpen(true) }}>
      <svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true">
        <circle cx="9" cy="9" r="6.8" strokeWidth="2.2" className="usage-ring-track"
          strokeDasharray={used === null ? "2.8 1.4" : undefined} />
        {used !== null && <circle cx="9" cy="9" r="6.8" strokeWidth="2.2" stroke="currentColor"
          pathLength="100" strokeDasharray={Math.min(used, 100) + " 100"} transform="rotate(-90 9 9)" />}
      </svg>
    </Popover.Trigger>
    <Popover.Portal>
      <Popover.Positioner side="top" align="center" sideOffset={8} collisionPadding={12} className="usage-positioner"
        anchor={() => window.matchMedia("(max-width: 640px)").matches ? trigger.current?.form ?? trigger.current : trigger.current}>
        <Popover.Popup className="usage-card" aria-label="上下文用量明细" initialFocus={false} finalFocus={false}>
          {usage ? <UsageDetails usage={usage} differentModel={!!selectedModelId && selectedModelId !== usage.model.id} />
            : <p>暂无用量数据</p>}
          {lastCompaction && <>
            <div className="usage-heading usage-total"><strong>最近压缩</strong>
              <span>{{ auto: "自动压缩", overflow: "超限重试", manual: "手动压缩" }[lastCompaction.trigger]}</span></div>
            <dl className="usage-rows">
              <div><dt>时间</dt><dd>{new Date(lastCompaction.at).toLocaleString("zh-CN")}</dd></div>
              <div><dt>估算用量</dt><dd>{tokens(lastCompaction.before_tokens)} → {tokens(lastCompaction.after_tokens)}</dd></div>
            </dl>
          </>}
        </Popover.Popup>
      </Popover.Positioner>
    </Popover.Portal>
  </Popover.Root>
}
