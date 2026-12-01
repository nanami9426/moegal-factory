import { useLayoutEffect, useRef, useState, type ComponentProps, type UIEvent } from "react"
import { defaultComponents, Streamdown } from "streamdown"

const DefaultPre = defaultComponents.pre
const codeBody = '[data-streamdown="code-block-body"]'

function ScrollingPre(props: ComponentProps<typeof DefaultPre>) {
  const block = useRef<HTMLDivElement>(null)
  const readingTop = useRef<number | null>(null)

  useLayoutEffect(() => {
    const root = block.current
    if (!root) return
    let previousBody: HTMLElement | null = null
    const follow = () => {
      const body = root.querySelector<HTMLElement>(codeBody)
      if (!body) return
      if (readingTop.current === null) body.scrollTop = body.scrollHeight
      else if (body !== previousBody) body.scrollTop = readingTop.current
      previousBody = body
    }
    // The lazy highlighter can replace the initial code body after the reader has scrolled.
    const observer = new MutationObserver(follow)
    observer.observe(root, { childList: true, characterData: true, subtree: true })
    follow()
    return () => observer.disconnect()
  }, [])

  function trackScroll(event: UIEvent<HTMLDivElement>) {
    const body = event.target
    if (body instanceof HTMLElement && body.matches(codeBody)) {
      const atBottom = body.scrollHeight - body.clientHeight - body.scrollTop <= 2
      readingTop.current = atBottom ? null : body.scrollTop
    }
  }

  return <div ref={block} onScrollCapture={trackScroll}><DefaultPre {...props} /></div>
}

const components = { pre: ScrollingPre }

export default function ReplyMarkdown({ text, streaming }: { text: string; streaming: boolean }) {
  // Changing renderer on the last chunk would remount the code blocks under the reader.
  const [mode] = useState<"streaming" | "static">(streaming ? "streaming" : "static")
  return (
    <Streamdown mode={mode} isAnimating={streaming} parseIncompleteMarkdown={streaming}
      components={mode === "streaming" ? components : undefined} codeBlockMaxHeight={0}
      className="markdown" controls={false}>{text}</Streamdown>
  )
}
