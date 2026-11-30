import { useRef, type KeyboardEvent, type ReactNode, type RefObject } from "react"
import { ArrowUp, CornerDownLeft, LoaderCircle } from "lucide-react"

import { InputGroup, InputGroupAddon, InputGroupButton, InputGroupTextarea } from "./ui/input-group"

interface ComposerProps {
  draft: string
  busy: boolean
  expired: boolean
  hasModel: boolean
  children: ReactNode
  inputRef: RefObject<HTMLTextAreaElement | null>
  onDraft: (text: string) => void
  onSend: () => void
}

export function ChatComposer({ draft, busy, expired, hasModel, children, inputRef, onDraft, onSend }: ComposerProps) {
  const composing = useRef(false)
  const compositionEndedAt = useRef(-Infinity)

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
      onSend()
    }}>
      <InputGroup className="composer">
        <InputGroupTextarea
          ref={inputRef}
          aria-label="消息"
          placeholder={expired ? "开始新对话后继续提问" : "给 Moegal 发消息…"}
          rows={1}
          value={busy ? "" : draft}
          readOnly={busy || expired}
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
          <InputGroupButton
            type="submit" size="icon-sm" className="send-button" aria-label="发送消息"
            title="发送消息" disabled={busy || expired || !draft.trim() || !hasModel}
          >
            {busy ? <LoaderCircle className="spinner" /> : <ArrowUp />}
          </InputGroupButton>
        </InputGroupAddon>
      </InputGroup>
      <p className="keyboard-hint">
        <span><kbd>Enter <CornerDownLeft /></kbd> 发送</span>
        <span className="hint-divider" aria-hidden="true" />
        <span><kbd>Shift + Enter</kbd> 换行</span>
      </p>
    </form>
  )
}
