import { lazy, Suspense, useEffect, useId, useState } from "react"
import { ChevronRight } from "lucide-react"

import type { Turn } from "./session"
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
  const waiting = turn.status === "streaming" && !turn.assistant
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
                    {turn.executions?.map(card => (
                      <details className="execution-card" key={card.id}>
                        <summary>命令执行 · {card.status === "running" ? "运行中" : card.status === "completed"
                          ? `退出码 ${card.exit_code}` : card.status === "interrupted" ? "已中断" : "失败"}</summary>
                        <pre><code>{card.command}</code></pre>
                        {card.stdout && <><strong>标准输出</strong><pre>{card.stdout}</pre></>}
                        {card.stderr && <><strong>标准错误</strong><pre>{card.stderr}</pre></>}
                        {card.truncated && <small>输出已截断</small>}
                      </details>
                    ))}
                    {turn.assistant && (
                      <>
                        <Suspense fallback={<div className="markdown plain-reply">{turn.assistant}</div>}>
                          <ReplyMarkdown text={turn.assistant} streaming={turn.status === "streaming"} />
                        </Suspense>
                        <CopyButton label="复制回答" text={turn.assistant} />
                      </>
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
