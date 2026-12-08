import { Fragment, lazy, Suspense, useEffect, useId, useState } from "react"
import { CircleAlert, CircleCheck, ChevronRight, Download, FileText } from "lucide-react"

import { sessionPath, type BackgroundTask, type TaskNotice, type Turn, type UploadRef } from "./session"
import { fileSize } from "@/workspaces/uploads"
import type { ModelOption } from "@/models/use-model-catalog"
import { CommandActivity } from "./command-activity"
import { TaskActivity, taskLabel, taskTone } from "./task-activity"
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
  sessionId: string | null
  turns: Turn[]
  preview?: { from: ModelOption; to: ModelOption }
  tasks: BackgroundTask[]
  onShowTask: (id: string) => void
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
  const waiting = turn.status === "streaming" && !turn.assistant && !turn.executions?.length && !turn.tasks?.length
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

type NoticeTask = BackgroundTask & { notice: TaskNotice }
type ShowTask = (id: string) => void

function CompletionNote({ task, onShow }: { task: NoticeTask; onShow: ShowTask }) {
  const Icon = task.state === "completed" ? CircleCheck : CircleAlert
  return <button type="button" className="task-note" data-tone={taskTone(task)} onClick={() => onShow(task.id)}>
    <Icon aria-hidden="true" /><span>任务「{task.description}」{taskLabel(task)}</span><ChevronRight aria-hidden="true" />
  </button>
}

function TextWithNotices({ text = "", notices, onShow, streaming = false }: {
  text?: string | null; notices: NoticeTask[]; onShow: ShowTask; streaming?: boolean
}) {
  if (!notices.length) return text ? <ReplyText text={text} streaming={streaming} /> : null
  // The Harness records Unicode code points. JS substring offsets count UTF-16 units.
  const chars = Array.from(text ?? "")
  let cursor = 0
  const pieces = notices.map(task => {
    const end = Math.min(chars.length, Math.max(cursor, task.notice.text_offset))
    const before = chars.slice(cursor, end).join("")
    cursor = end
    return <Fragment key={task.id}>{before && <ReplyText text={before} />}
      <CompletionNote task={task} onShow={onShow} /></Fragment>
  })
  return <>{pieces}{cursor < chars.length && <ReplyText text={chars.slice(cursor).join("")} streaming={streaming} />}</>
}

function TurnContent({ turn, notices, onShow }: {
  turn: Turn; notices: NoticeTask[]; onShow: ShowTask
}) {
  const commands = turn.executions ?? []
  const tasks = turn.tasks ?? []
  const order = turn.activity ?? []
  const byId = new Map(commands.map(card => [card.id, card]))
  const tasksById = new Map(tasks.map(task => [task.id, task]))
  // Older interrupted turns may have cards without a saved position.
  const placed = new Set(order.map(item => item.id))
  const items = [...order,
    ...commands.filter(card => !placed.has(card.id)).map(card => ({ kind: "command", id: card.id, preamble: card.preamble })),
    ...tasks.filter(task => !placed.has(task.id)).map(task => ({ kind: "task", id: task.id, preamble: "" }))]
  const legacyPartial = !order.length && turn.status === "failed" && commands.length > 0
    && commands.every(card => card.preamble == null)
  const atStep = (index: number) => notices.filter(task => Math.min(task.notice.activity_index, items.length) === index)
    .map(task => task.notice.attempt !== (turn.attempt ?? 1) && index === items.length
      ? { ...task, notice: { ...task.notice, text_offset: 0 } } : task)
    .sort((a, b) => a.notice.text_offset - b.notice.text_offset)
  return (
    <>
      {legacyPartial && turn.assistant && <ReplyText text={turn.assistant} />}
      {items.length > 0 && (
        <ul className="command-list" aria-label="命令执行记录">
          {items.map((item, index) => {
            const command = item.kind === "command" ? byId.get(item.id) : undefined
            const task = item.kind === "task" ? tasksById.get(item.id) : undefined
            return <li key={item.id}>
              <TextWithNotices text={item.preamble} notices={atStep(index)} onShow={onShow} />
              {command && <CommandActivity execution={command} />}
              {task && <TaskActivity task={task} onShow={onShow} />}
            </li>
          })}
        </ul>
      )}
      {turn.status === "streaming" && !turn.assistant && items.at(-1)?.kind === "command" && commands.at(-1)?.status !== "running"
        && <div className="thinking" role="status">正在根据命令结果回答…</div>}
      <TextWithNotices text={legacyPartial ? "" : turn.assistant} notices={atStep(items.length)} onShow={onShow}
        streaming={turn.status === "streaming"} />
      {turn.assistant && <CopyButton label="复制回答" text={turn.assistant} />}
    </>
  )
}

function ModelChange({ from, to }: { from: ModelOption; to: ModelOption }) {
  return <p className="model-change">模型已从 {from.name} 切换到 {to.name}</p>
}

function AttachmentCard({ file, sessionId }: { file: UploadRef; sessionId: string | null }) {
  const dot = file.name.lastIndexOf(".")
  const type = (dot > 0 && file.name.slice(dot + 1).toUpperCase()) || "文件"
  const details = <>
    <span className="attachment-icon" aria-hidden="true"><FileText size={20} /></span>
    <span className="attachment-details">
      <span className="attachment-name">{file.name}</span>
      <span className="attachment-meta">{file.deleted ? "文件已删除" : type + " · " + fileSize(file.size)}</span>
    </span>
  </>
  if (file.deleted || !sessionId) return <div className="message-attachment">{details}</div>
  return <a className="message-attachment" href={sessionPath(sessionId) + "/uploads/" + encodeURIComponent(file.id)}
    download={file.name} title={"下载 " + file.name}>
    {details}<Download className="attachment-download" size={15} aria-hidden="true" />
  </a>
}

export function ChatThread({ sessionId, turns, preview, tasks, onShowTask, onRetry, canRetry }: ThreadProps) {
  const notices = tasks.filter((task): task is NoticeTask => !!task.notice)
    .sort((a, b) => Date.parse(a.notice.at) - Date.parse(b.notice.at))
  const inline = new Map<string, NoticeTask[]>()
  const standalone = new Map<string | undefined, NoticeTask[]>()
  for (const task of notices) {
    const id = task.notice.turn_id
    if (id && turns.some(turn => turn.id === id)) {
      inline.set(id, [...(inline.get(id) ?? []), task])
    } else {
      const at = Date.parse(task.notice.at)
      const next = turns.find(turn => turn.created_at && Date.parse(turn.created_at) >= at)?.id
      standalone.set(next, [...(standalone.get(next) ?? []), task])
    }
  }
  const notesBefore = (id?: string) => standalone.get(id)?.map(task =>
    <MessageScrollerItem key={task.id} messageId={task.id}><CompletionNote task={task} onShow={onShowTask} /></MessageScrollerItem>)
  return (
    <MessageScrollerProvider autoScroll defaultScrollPosition="end">
      <MessageScroller className="thread">
        <MessageScrollerViewport aria-label="聊天消息">
          <MessageScrollerContent className="thread-content" aria-live="polite">
            {turns.map(turn => <Fragment key={turn.id}>
              {notesBefore(turn.id)}
              <MessageScrollerItem messageId={turn.id} className="turn">
                {turn.switched_from && <ModelChange from={turn.switched_from} to={turn.model} />}
                {!turn.task_update && <Message align="end" aria-label="你" className="user-message">
                  {!!turn.attachments?.length && <ul className="message-attachments" aria-label="本条消息的附件">
                    {turn.attachments.map(file => <li key={file.id}><AttachmentCard file={file} sessionId={sessionId} /></li>)}
                  </ul>}
                  {turn.user && <>
                    <Bubble variant="tinted" align="end" className="user-bubble">
                      <BubbleContent>{turn.user}</BubbleContent>
                    </Bubble>
                    <CopyButton label="复制提问" text={turn.user} />
                  </>}
                </Message>}
                <Message className="assistant-message" aria-label="Moegal 的回复">
                  <div className="assistant-byline">
                    <Monogram size="avatar" />Moegal
                    <span className="reply-model">{turn.model.name}{turn.task_update && " | 任务更新"}</span>
                  </div>
                  <MessageContent>
                    <ThinkingProcess key={turn.attempt ?? 1} turn={turn} />
                    <TurnContent turn={turn} notices={inline.get(turn.id) ?? []} onShow={onShowTask} />
                    {turn.error === "user_stopped" ? <p className="stopped-reply">用户已中止</p> : turn.status === "failed" && (
                      <div className="chat-notice" role="alert">
                        <span>{turn.error === "context_window_full" ? "当前请求超过上下文窗口，请缩短提问或选择窗口更大的模型。"
                          : turn.error === "model_unavailable" ? "模型已不可用，请重新选择。"
                          : turn.executions?.length ? "回答未完成。命令记录已保存。" : "回复已中断。"}</span>
                        <button type="button" onClick={() => onRetry(turn)} disabled={!canRetry}>
                          {turn.executions?.length ? "继续回答" : "重新生成"}
                        </button>
                      </div>
                    )}
                  </MessageContent>
                </Message>
              </MessageScrollerItem>
            </Fragment>)}
            {notesBefore()}
            {preview && <MessageScrollerItem messageId="model-preview"><ModelChange {...preview} /></MessageScrollerItem>}
          </MessageScrollerContent>
        </MessageScrollerViewport>
        <MessageScrollerButton size="sm" className="scroll-latest" aria-label="跳到最新消息">
          最新消息
        </MessageScrollerButton>
      </MessageScroller>
    </MessageScrollerProvider>
  )
}
