import { useContext, useLayoutEffect, useRef, useState, type ComponentProps, type UIEvent } from "react"
import { defaultComponents, defaultRehypePlugins, defaultRemarkPlugins, Streamdown } from "streamdown"
import { TextQuote } from "lucide-react"
import { DesktopMenu, QuoteSelection, copyAction, type MenuAction } from "@/components/ui/context-menu"
import { CopyButton } from "./copy-button"
import { attachFencedCode, rememberFencedCode } from "./markdown-code"

const DefaultPre = defaultComponents.pre
const codeBody = '[data-streamdown="code-block-body"]'
const remarkPlugins = [...Object.values(defaultRemarkPlugins), rememberFencedCode]
const rehypePlugins = [...Object.values(defaultRehypePlugins), attachFencedCode]

function CopyablePre(props: ComponentProps<typeof DefaultPre>) {
  const quote = useContext(QuoteSelection)
  const original = props.node?.data?.clipboardText
  const code = props.node?.children.find(node => node.type === "element" && node.tagName === "code")
  const text = typeof original === "string" ? original
    : code?.type === "element" ? code.children.map(child => child.type === "text" ? child.value : "").join("") : ""
  const items: MenuAction[] = text ? [copyAction("复制代码", text)] : []
  if (text && quote) items.push({ label: "引用到输入框", icon: TextQuote, run: () => quote(text) })
  return <DesktopMenu label="代码操作" items={items}>
    <div className="copyable-code">
      <DefaultPre {...props} />
      <CopyButton label="复制代码" text={text} />
    </div>
  </DesktopMenu>
}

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

  return <div ref={block} onScrollCapture={trackScroll}><CopyablePre {...props} /></div>
}

const streamingComponents = { pre: ScrollingPre }
const staticComponents = { pre: CopyablePre }

export default function ReplyMarkdown({ text, streaming }: { text: string; streaming: boolean }) {
  // Changing renderer on the last chunk would remount the code blocks under the reader.
  const [mode] = useState<"streaming" | "static">(streaming ? "streaming" : "static")
  return (
    <Streamdown mode={mode} isAnimating={streaming} parseIncompleteMarkdown={streaming}
      components={mode === "streaming" ? streamingComponents : staticComponents} remarkPlugins={remarkPlugins}
      rehypePlugins={rehypePlugins} codeBlockMaxHeight={0}
      className="markdown" controls={false}>{text}</Streamdown>
  )
}
