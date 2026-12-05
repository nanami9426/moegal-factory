import { lazy, Suspense, useEffect, useId, useState } from "react"
import { ChevronRight } from "lucide-react"

import type { Turn } from "./session"
import { CommandActivity } from "./command-activity"
import { CopyButton } from "./copy-button"
import { Monogram } from "@/components/monogram"
import { Bubble, BubbleContent } from "@/components/ui/bubble"
import { Message, MessageContent } from "@/components/ui/message"
import {
  MessageScroller, MessageScrollerButton, MessageScrollerContent, MessageScrollerItem,
  MessageScrollerProvider, MessageScrollerViewport,
} from "@/components/ui/message-scroller"

const ReplyMarkdown = lazy(() => import("./reply-markdown"))

interface ThreadProps {
  turns: Turn[]
  onRetry: (turn: Turn) => void
  canRetry: boolean
}

function ReplyProgress({ since }: { since?: string | null }) {
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    if (!since) return
    setNow(Date.now())
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [since])

  return (
    <span className="thinking">
      <span className="thinking-dots" aria-hidden="true"><i /><i /><i /></span>
      {since ? "正在思考" : "正在回复"}
      {since && <span aria-hidden="true">{Math.max(0, Math.floor((now - Date.parse(since)) / 1000))} 秒</span>}
    </span>
  )
}

function ThinkingProcess({ turn }: { turn: Turn }) {
  const contentId = useId()
  const [userExpanded, setUserExpanded] = useState<boolean | null>(null)
  const waiting = turn.status === "streaming" && !turn.assistant && !turn.executions?.length
  if (!turn.thinking?.trim()) {
    return waiting ? <div role="status"><ReplyProgress since={turn.thinking_started_at} /></div> : null
  }
  const expanded = userExpanded ?? waiting
  return (
    <div>
      <button type="button" className="thinking-toggle" aria-expanded={expanded} aria-controls={contentId}
        onClick={() => setUserExpanded(!expanded)}>
        {waiting ? <ReplyProgress since={turn.thinking_started_at} /> : "思考过程"}
        <ChevronRight aria-hidden="true" />
      </button>
      <div className="thinking-text" id={contentId} hidden={!expanded}>{expanded && turn.thinking}</div>
    </div>
  )
}

function ReplyText({ text, streaming = false }: { text: string; streaming?: boolean }) {
  return (
    <Suspense fallback={<div className="markdown plain-reply">{text}</div>}>
      <ReplyMarkdown text={text} streaming={streaming} />
    </Suspense>
  )
}

function TurnContent({ turn }: { turn: Turn }) {
  const commands = turn.executions ?? []
  // A legacy failed turn only retained one partial reply and a separate list of commands.
  const legacyPartial = turn.status === "failed" && commands.length > 0 && commands.every(card => card.preamble == null)
  return (
    <>
      {legacyPartial && turn.assistant && <ReplyText text={turn.assistant} />}
      {commands.length > 0 && (
        <ul className="command-list" aria-label="命令执行记录">
          {commands.map(execution => (
            <li key={execution.id}>
              {execution.preamble && <ReplyText text={execution.preamble} />}
              <CommandActivity execution={execution} />
            </li>
          ))}
        </ul>
      )}
      {turn.status === "streaming" && !turn.assistant && commands.length > 0 && commands.at(-1)?.status !== "running"
        && <div className="thinking" role="status">正在根据命令结果回答…</div>}
      {!legacyPartial && turn.assistant && <ReplyText text={turn.assistant} streaming={turn.status === "streaming"} />}
      {turn.assistant && <CopyButton label="复制回答" text={turn.assistant} />}
    </>
  )
}

export function ChatThread({ turns, onRetry, canRetry }: ThreadProps) {
  return (
    <MessageScrollerProvider autoScroll defaultScrollPosition="end">
      <MessageScroller className="thread">
        <MessageScrollerViewport aria-label="聊天消息">
          <MessageScrollerContent className="thread-content" aria-live="polite">
            {turns.map(turn => (
              <MessageScrollerItem key={turn.id} messageId={turn.id} className="turn">
                <Message align="end" aria-label="你" className="user-message">
                  <Bubble variant="tinted" align="end" className="user-bubble">
                    <BubbleContent>{turn.user}</BubbleContent>
                  </Bubble>
                  <CopyButton label="复制提问" text={turn.user} />
                </Message>
                <Message className="assistant-message" aria-label="Moegal 的回复">
                  <div className="assistant-byline">
                    <Monogram size="avatar" />Moegal
                    <span className="reply-model">{turn.model.name}</span>
                  </div>
                  <MessageContent>
                    <ThinkingProcess key={turn.attempt ?? 1} turn={turn} />
                    <TurnContent turn={turn} />
                    {turn.status === "failed" && (
                      <div className="chat-notice" role="alert">
                        <span>{turn.error === "model_unavailable" ? "模型已不可用，请重新选择。"
                          : turn.executions?.length ? "回答未完成。命令记录已保存。" : "回复已中断。"}</span>
                        <button type="button" onClick={() => onRetry(turn)} disabled={!canRetry}>
                          {turn.executions?.length ? "继续回答" : "重新生成"}
                        </button>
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
