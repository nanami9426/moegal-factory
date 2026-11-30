import { lazy, Suspense } from "react"

import type { Turn } from "@/use-chat"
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
  pending: Omit<Turn, "assistant"> | null
}

export function ChatThread({ turns, pending }: ThreadProps) {
  const visibleTurns: (Omit<Turn, "assistant"> & { assistant?: string })[] = pending ? [...turns, pending] : turns
  return (
    <MessageScrollerProvider autoScroll defaultScrollPosition="end">
      <MessageScroller className="thread">
        <MessageScrollerViewport aria-label="聊天消息">
          <MessageScrollerContent className="thread-content" aria-live="polite">
            {visibleTurns.map(turn => (
              <MessageScrollerItem key={turn.id} messageId={turn.id} className="turn">
                <Message align="end" aria-label="你">
                  <Bubble variant="tinted" align="end" className="user-bubble">
                    <BubbleContent>{turn.user}</BubbleContent>
                  </Bubble>
                </Message>
                <Message className="assistant-message" aria-label="Moegal 的回复">
                  <div className="assistant-byline">
                    <Monogram size="avatar" />Moegal
                    {turn.model && <span className="reply-model">{turn.model.name}</span>}
                  </div>
                  <MessageContent>
                    {turn.assistant !== undefined ? (
                      <Suspense fallback={<div className="markdown plain-reply">{turn.assistant}</div>}>
                        <Markdown mode="static" className="markdown" controls={false}>{turn.assistant}</Markdown>
                      </Suspense>
                    ) : (
                      <div className="thinking" role="status">
                        <span className="thinking-dots" aria-hidden="true"><i /><i /><i /></span>
                        正在回复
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
