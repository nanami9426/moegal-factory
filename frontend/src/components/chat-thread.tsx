import { lazy, Suspense } from "react"

import type { Turn } from "@/use-sessions"
import { Monogram } from "./monogram"
import { Bubble, BubbleContent } from "./ui/bubble"
import { Message, MessageContent } from "./ui/message"
import {
  MessageScroller, MessageScrollerButton, MessageScrollerContent, MessageScrollerItem,
  MessageScrollerProvider, MessageScrollerViewport,
} from "./ui/message-scroller"

const Markdown = lazy(() => import("streamdown").then(({ Streamdown }) => ({ default: Streamdown })))

interface ThreadProps {
  turns: Turn[]
  onRetry: (turn: Turn) => void
  canRetry: boolean
}

export function ChatThread({ turns, onRetry, canRetry }: ThreadProps) {
  return (
    <MessageScrollerProvider autoScroll defaultScrollPosition="end">
      <MessageScroller className="thread">
        <MessageScrollerViewport aria-label="聊天消息">
          <MessageScrollerContent className="thread-content" aria-live="polite">
            {turns.map(turn => (
              <MessageScrollerItem key={turn.id} messageId={turn.id} className="turn">
                <Message align="end" aria-label="你">
                  <Bubble variant="tinted" align="end" className="user-bubble">
                    <BubbleContent>{turn.user}</BubbleContent>
                  </Bubble>
                </Message>
                <Message className="assistant-message" aria-label="Moegal 的回复">
                  <div className="assistant-byline">
                    <Monogram size="avatar" />Moegal
                    <span className="reply-model">{turn.model.name}</span>
                  </div>
                  <MessageContent>
                    {turn.assistant && (
                      <Suspense fallback={<div className="markdown plain-reply">{turn.assistant}</div>}>
                        <Markdown mode={turn.status === "streaming" ? "streaming" : "static"}
                          className="markdown" controls={false}>{turn.assistant}</Markdown>
                      </Suspense>
                    )}
                    {turn.status === "streaming" && !turn.assistant && (
                      <div className="thinking" role="status">
                        <span className="thinking-dots" aria-hidden="true"><i /><i /><i /></span>
                        正在回复
                      </div>
                    )}
                    {turn.status === "failed" && (
                      <div className="chat-notice" role="alert">
                        <span>{turn.error === "model_unavailable" ? "模型已不可用，请重新选择。" : "回复已中断。"}</span>
                        <button type="button" onClick={() => onRetry(turn)} disabled={!canRetry}>重新生成</button>
                      </div>
                    )}
                  </MessageContent>
                </Message>
              </MessageScrollerItem>
            ))}
          </MessageScrollerContent>
        </MessageScrollerViewport>
        <MessageScrollerButton size="sm" className="scroll-latest" aria-label="跳到最新消息">
          最新消息
        </MessageScrollerButton>
      </MessageScroller>
    </MessageScrollerProvider>
  )
}
