import { useEffect, useId, useState } from "react"
import { Tooltip } from "@base-ui/react/tooltip"
import { Check, Copy, RotateCcw } from "lucide-react"

export function CopyButton({ text, label }: { text: string; label: string }) {
  const tooltipId = useId()
  const [feedback, setFeedback] = useState<{ message: "已复制" | "复制失败" } | null>(null)
  useEffect(() => {
    if (feedback?.message !== "已复制") return
    const timer = window.setTimeout(() => setFeedback(null), 2000)
    return () => window.clearTimeout(timer)
  }, [feedback])

  async function copy() {
    try {
      await navigator.clipboard.writeText(text)
      setFeedback({ message: "已复制" })
    } catch {
      setFeedback({ message: "复制失败" })
    }
  }

  const Icon = feedback ? (feedback.message === "已复制" ? Check : RotateCcw) : Copy
  return (
    <Tooltip.Root disabled={!text}>
      <Tooltip.Trigger delay={150} className="copy-button" aria-label={label} data-feedback={feedback?.message} onClick={copy}
        render={(props, state) => <button {...props} type="button" disabled={!text} aria-describedby={state.open ? tooltipId : undefined} />}>
        <Icon aria-hidden="true" />
        <span className="copy-feedback" aria-live="polite">{feedback?.message}</span>
      </Tooltip.Trigger>
      <Tooltip.Portal>
        <Tooltip.Positioner className="copy-tooltip-positioner" sideOffset={5}>
          <Tooltip.Popup id={tooltipId} role="tooltip" className="copy-tooltip">复制</Tooltip.Popup>
        </Tooltip.Positioner>
      </Tooltip.Portal>
    </Tooltip.Root>
  )
}
