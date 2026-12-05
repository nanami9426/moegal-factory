import { useRef, useState, type KeyboardEvent, type ReactNode, type RefObject } from "react"
import { ArrowUp, ListEnd, LoaderCircle, Square, Trash2, Undo2 } from "lucide-react"

import { InputGroup, InputGroupAddon, InputGroupButton, InputGroupTextarea } from "@/components/ui/input-group"
import type { QueuedMessage } from "./session"

export function MessageQueue({ messages, onCancel, inputRef }: {
  messages: QueuedMessage[]
  onCancel: (id: string, restore: boolean) => Promise<boolean>
  inputRef: RefObject<HTMLTextAreaElement | null>
}) {
  const [pending, setPending] = useState<Set<string>>(new Set())
  const [error, setError] = useState("")
  async function cancel(id: string, restore: boolean) {
    setPending(previous => new Set(previous).add(id))
    setError("")
    try {
      if (await onCancel(id, restore) && restore) inputRef.current?.focus()
    } catch (cause) {
      setError(cause instanceof TypeError ? "取消失败，请重试。" : cause instanceof Error ? cause.message : "取消失败，请重试。")
    } finally {
      setPending(previous => {
        const next = new Set(previous)
        next.delete(id)
        return next
      })
    }
  }
  return <>
    {messages.length > 0 && <div className="message-queue">
      <div className="message-queue-heading">待发送</div>
      <ol aria-label="待发送消息">
        {messages.map(item => <li key={item.id}>
          <span className="queued-text">{item.user}</span>
          <button type="button" aria-label="撤销" title="撤销并放回输入框" disabled={pending.has(item.id)}
            onClick={() => void cancel(item.id, true)}><Undo2 /></button>
          <button type="button" aria-label="删除" title="删除待发送消息" disabled={pending.has(item.id)}
            onClick={() => void cancel(item.id, false)}><Trash2 /></button>
        </li>)}
      </ol>
    </div>}
    {error && <p className="chat-notice" role="alert">{error}</p>}
  </>
}

interface ComposerProps {
  draft: string
  busy: boolean
  submitting: boolean
  canStop: boolean
  stopping: boolean
  onStop: () => void
  expired: boolean
  hasModel: boolean
  children: ReactNode
  inputRef: RefObject<HTMLTextAreaElement | null>
  onDraft: (text: string) => void
  onSend: () => void
}

export function ChatComposer({ draft, busy, submitting, canStop, stopping, expired, hasModel, children, inputRef, onDraft, onSend, onStop }: ComposerProps) {
  const composing = useRef(false)
  const compositionEndedAt = useRef(-Infinity)
  const showStop = !draft.trim() && (canStop || stopping)

  function onKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key !== "Enter" || event.shiftKey) return
    // Some IMEs end composition just before dispatching the confirming Enter.
    if (composing.current || event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229
      || performance.now() - compositionEndedAt.current < 30) return
    event.preventDefault()
    event.currentTarget.form?.requestSubmit()
  }

  return (
    <form className="composer-form" aria-label="发送聊天消息" onSubmit={event => {
      event.preventDefault()
      if (!submitting && !expired && hasModel && draft.trim()) onSend()
    }}>
      <InputGroup className="composer">
        <InputGroupTextarea
          ref={inputRef}
          aria-label="消息"
          placeholder={expired ? "开始新对话后继续提问" : "给 Moegal 发消息…"}
          rows={1}
          value={draft}
          readOnly={expired}
          onChange={event => onDraft(event.target.value)}
          onCompositionStart={() => { composing.current = true }}
          onCompositionEnd={() => {
            composing.current = false
            compositionEndedAt.current = performance.now()
          }}
          onKeyDown={onKeyDown}
        />
        <InputGroupAddon align="block-end" className="composer-tools">
          {children}
          {showStop ? <InputGroupButton type="button" size="icon-sm" className="send-button"
            aria-label={stopping ? "正在中止" : "中止当前聊天"} title={stopping ? "正在中止" : "中止当前聊天"}
            disabled={stopping} onClick={onStop}>
            {stopping ? <LoaderCircle className="spinner" /> : <Square size={15} fill="currentColor" />}
          </InputGroupButton> : <InputGroupButton
            type="submit" size="icon-sm" className="send-button" aria-label="发送消息"
            title={busy ? "加入待发送队列" : "发送消息"} disabled={submitting || expired || !draft.trim() || !hasModel}
          >
            {submitting ? <LoaderCircle className="spinner" /> : busy || canStop ? <ListEnd /> : <ArrowUp />}
          </InputGroupButton>}
        </InputGroupAddon>
      </InputGroup>
    </form>
  )
}
