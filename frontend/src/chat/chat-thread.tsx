import { Fragment, lazy, Suspense, useContext, useEffect, useId, useState } from "react"
import { ChevronRight, Download, FileText } from "lucide-react"

import { useAccount } from "@/auth/session"
import { sessionPath, type BackgroundTask, type Turn, type UploadRef } from "./session"
import { fileSize, ImageThumbnail } from "@/workspaces/uploads"
import { FilePreview } from "@/workspaces/file-preview"
import { ChatModelLabel, type ModelOption } from "@/models/use-model-catalog"
import { replyModelLabel } from "@/models/effort"
import { CommandActivity } from "./command-activity"
import { WebActivity } from "./web-activity"
import { TaskActivity } from "./task-activity"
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
  provisionalTurnId?: string
  preview?: { from: ModelOption; to: ModelOption }
  unattachedTasks: BackgroundTask[]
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
  const waiting = turn.status === "streaming" && !turn.assistant && !turn.executions?.length
    && !turn.tasks?.length && !turn.web_cards?.length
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

function TurnContent({ turn, onShow }: {
  turn: Turn; onShow: (id: string) => void
}) {
  const commands = turn.executions ?? []
  const tasks = turn.tasks ?? []
  const web = turn.web_cards ?? []
  const order = turn.activity ?? []
  const byId = new Map(commands.map(card => [card.id, card]))
  const tasksById = new Map(tasks.map(task => [task.id, task]))
  const webById = new Map(web.map(card => [card.id, card]))
  // Older interrupted turns may have cards without a saved position.
  const placed = new Set(order.map(item => item.id))
  const items = [...order,
    ...commands.filter(card => !placed.has(card.id)).map(card => ({ kind: "command", id: card.id, preamble: card.preamble })),
    ...tasks.filter(task => !placed.has(task.id)).map(task => ({ kind: "task", id: task.id, preamble: "" }))]
  const legacyPartial = !order.length && turn.status === "failed" && commands.length > 0
    && commands.every(card => card.preamble == null)
  return (
    <>
      {legacyPartial && turn.assistant && <ReplyText text={turn.assistant} />}
      {items.length > 0 && (
        <ul className="command-list" aria-label={web.length ? "工具调用记录" : "命令执行记录"}>
          {items.map(item => {
            const command = item.kind === "command" ? byId.get(item.id) : undefined
            const task = item.kind === "task" ? tasksById.get(item.id) : undefined
            const page = item.kind === "web" ? webById.get(item.id) : undefined
            return <li key={item.kind + item.id}>
              {item.preamble && <ReplyText text={item.preamble} />}
              {command && <CommandActivity execution={command} />}
              {task && <TaskActivity task={task} onShow={onShow} />}
              {page && <WebActivity card={page} />}
            </li>
          })}
        </ul>
      )}
      {turn.status === "streaming" && !turn.assistant && items.at(-1)?.kind === "command" && commands.at(-1)?.status !== "running"
        && <div className="thinking" role="status">正在根据命令结果回答…</div>}
      {turn.status === "streaming" && !turn.assistant && items.at(-1)?.kind === "web" && !web.some(c => c.status === "running")
        && <div className="thinking" role="status">正在整理网页资料…</div>}
      {!legacyPartial && turn.assistant && <ReplyText text={turn.assistant} streaming={turn.status === "streaming"} />}
      {turn.assistant && <CopyButton label="复制回答" text={turn.assistant} />}
    </>
  )
}

function ModelChange({ from, to }: { from: ModelOption; to: ModelOption }) {
  const label = useContext(ChatModelLabel)
  return <p className="model-change">{label(from) === label(to)
    ? `已切换到另一款同名模型 ${label(to)}`
    : `模型已从 ${label(from)} 切换到 ${label(to)}`}</p>
}

function AttachmentCard({ file, sessionId, provisional }: { file: UploadRef; sessionId: string | null; provisional: boolean }) {
  const { api } = useAccount()
  const dot = file.name.lastIndexOf(".")
  const type = (dot > 0 && file.name.slice(dot + 1).toUpperCase()) || "文件"
  const details = <>
    <span className="attachment-icon" aria-hidden="true"><FileText size={20} /></span>
    <span className="attachment-details">
      <span className="attachment-name">{file.image_index ? "图" + file.image_index + "：" : ""}{file.name}</span>
      <span className="attachment-meta">{file.deleted ? "文件已删除" : type + " · " + fileSize(file.size)}</span>
    </span>
  </>
  if (file.deleted || !sessionId) return <div className="message-attachment">{details}</div>
  const endpoint = sessionPath(sessionId) + "/uploads/" + encodeURIComponent(file.id)
  const download = !provisional && <a className="attachment-download" href={api.link(endpoint)} download={file.name}
    title={"下载 " + file.name} aria-label={"下载 " + file.name}><Download size={16} /></a>
  if (file.media_type) {
    const draft = "/uploads/drafts/" + encodeURIComponent(file.id) + "/preview"
    const label = file.image_index ? "图" + file.image_index + "：" : ""
    return <div className="message-attachment image-attachment">
      <ImageThumbnail file={file} endpoint={provisional ? draft : endpoint + "/preview"}
        fallback={provisional ? endpoint + "/preview" : undefined}
        caption={<span className="attachment-details image-attachment-footer">
          <span className="attachment-name" title={label + file.name}>{label}{file.name}</span>
          <span className="attachment-meta">{file.width}×{file.height} · {fileSize(file.size)}</span>
        </span>} />
      {download}
    </div>
  }
  return <div className="message-attachment file-attachment">
    <FilePreview file={file} endpoint={provisional ? undefined : endpoint}>{details}</FilePreview>
    {download}
  </div>
}

export function ChatThread({ sessionId, turns, provisionalTurnId, preview, unattachedTasks, onShowTask, onRetry, canRetry }: ThreadProps) {
  const label = useContext(ChatModelLabel)
  const activeTaskIds = new Set([...unattachedTasks, ...turns.flatMap(turn => turn.tasks ?? [])]
    .filter(task => ["submitting", "queued", "starting", "running"].includes(task.state)).map(task => task.id))
  // 找不到原轮次的历史任务按创建时间放在下一条回复之前。
  const standalone = new Map<string | undefined, BackgroundTask[]>()
  for (const task of [...unattachedTasks].sort((a, b) => a.created - b.created)) {
    const next = turns.find(turn => turn.created_at && Date.parse(turn.created_at) >= task.created * 1000)?.id
    const group = standalone.get(next)
    if (group) group.push(task)
    else standalone.set(next, [task])
  }
  const tasksBefore = (id?: string) => standalone.get(id)?.map(task =>
    <MessageScrollerItem key={task.id} messageId={task.id}><TaskActivity task={task} onShow={onShowTask} /></MessageScrollerItem>)
  return (
    <MessageScrollerProvider autoScroll defaultScrollPosition="end">
      <MessageScroller className="thread">
        <MessageScrollerViewport aria-label="聊天消息">
          <MessageScrollerContent className="thread-content" aria-live="polite">
            {turns.map(turn => <Fragment key={turn.id}>
              {tasksBefore(turn.id)}
              <MessageScrollerItem messageId={turn.id} className="turn">
                {turn.switched_from && <ModelChange from={turn.switched_from} to={turn.model} />}
                {!turn.task_update && <Message align="end" aria-label="你" className="user-message">
                  {!!turn.attachments?.length && <ul className="message-attachments" aria-label="本条消息的附件">
                    {turn.attachments.map(file => <li className={file.media_type && !file.deleted ? "image-attachment-item" : undefined} key={file.id}>
                      <AttachmentCard file={file} sessionId={sessionId} provisional={turn.id === provisionalTurnId} />
                    </li>)}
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
                    <span className="reply-model">{replyModelLabel(turn.model, label(turn.model))}{turn.task_update && " | 任务更新"}</span>
                  </div>
                  <MessageContent>
                    <ThinkingProcess key={turn.attempt ?? 1} turn={turn} />
                    <TurnContent turn={turn} onShow={onShowTask} />
                    {turn.status === "completed" && (
                      turn.waiting_task_ids?.some(id => activeTaskIds.has(id)) ||
                      turn.tasks?.some(task => activeTaskIds.has(task.id)))
                      && <p className="thinking" role="status">等待后台任务完成后自动继续</p>}
                    {turn.error === "user_stopped" && !turn.resumable ? <p className="stopped-reply">用户已中止</p> : turn.status === "failed" && (
                      <div className="chat-notice" role="alert">
                        <span>{turn.error === "context_window_full" ? "当前请求超过上下文窗口，请缩短提问或选择窗口更大的模型。"
                          : turn.error === "model_unavailable" ? "模型已不可用，请重新选择。"
                          : turn.error === "model_request_rejected" ? "模型请求被拒绝。请查看对话轨迹中的原因，或切换模型后继续回答。"
                          : turn.error === "loop_detected" ? "检测到重复且没有进展的操作，已保存进度。"
                          : turn.error === "upstream_quota_exceeded" ? "上游模型余额不足或额度已耗尽，执行进度已保存。请检查供应商账单或额度后继续回答。"
                          : turn.error === "upstream_retry_exhausted" ? "模型请求重试后仍未成功，已保存进度。"
                          : turn.error === "execution_paused" ? "执行已暂停，请核对已有结果后继续。"
                          : turn.error === "user_stopped" ? "用户已中止，已保存进度。"
                          : turn.resumable ? "回答中断，执行进度已保存。"
                          : turn.executions?.length ? "回答未完成。命令记录已保存。" : "回复已中断。"}</span>
                        <button type="button" onClick={() => onRetry(turn)} disabled={!canRetry}>
                          {turn.resumable || turn.executions?.length ? "继续回答" : "重新生成"}
                        </button>
                      </div>
                    )}
                  </MessageContent>
                </Message>
              </MessageScrollerItem>
            </Fragment>)}
            {tasksBefore()}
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
