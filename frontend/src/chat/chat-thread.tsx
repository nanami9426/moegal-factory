import { Fragment, lazy, Suspense, useContext, useEffect, useId, useRef, useState, type ReactNode } from "react"
import { ChevronRight, ClipboardPenLine, Download, Eye, FileText, Image, ListTree, Wrench } from "lucide-react"
import { DesktopMenu, copyAction, downloadAction, type MenuAction } from "@/components/ui/context-menu"
import { attachmentActions } from "@/desktop/native-files"

import { useAccount } from "@/auth/session"
import { sessionPath, type BackgroundTask, type TimelineItem, type Turn, type UploadRef } from "./session"
import { fileSize, ImageThumbnail } from "@/workspaces/uploads"
import { FilePreview, OriginalImage } from "@/workspaces/file-preview"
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
  onAppend: (text: string) => void
  onTrace?: () => void
  canRetry: boolean
}

function ReplyProgress({ since, thinking = !!since }: { since?: string | null; thinking?: boolean }) {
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
      {thinking ? "正在思考" : "正在回复"}
      {since && <span aria-hidden="true">{Math.max(0, Math.floor((now - Date.parse(since)) / 1000))} 秒</span>}
    </span>
  )
}

function ThinkingProcess({ text, since, waiting }: {
  text?: string; since?: string | null; waiting: boolean
}) {
  const contentId = useId()
  const [userExpanded, setUserExpanded] = useState<boolean | null>(null)
  if (!text?.trim()) {
    return waiting ? <div role="status"><ReplyProgress since={since} /></div> : null
  }
  const expanded = userExpanded ?? waiting
  return (
    <div>
      <button type="button" className="thinking-toggle" aria-expanded={expanded} aria-controls={contentId}
        onClick={() => setUserExpanded(!expanded)}>
        {waiting ? <ReplyProgress thinking since={since} /> : "思考过程"}
        <ChevronRight aria-hidden="true" />
      </button>
      <div className="thinking-text" id={contentId} hidden={!expanded}>{expanded && text}</div>
    </div>
  )
}

const toolLabels = new Map([
  ["list_directory", "查看目录"], ["file_info", "查看文件信息"], ["read_file", "读取文件"],
  ["read_binary", "读取二进制文件"], ["write_file", "写入文件"], ["manage_file", "管理文件"],
  ["list_uploads", "查看附件"], ["read_upload", "读取附件"], ["list_images", "查看图片列表"],
  ["read_image", "读取图片"], ["delete_memory_file", "删除记忆文件"], ["list_tasks", "查看任务"],
  ["get_task_result", "查看任务结果"], ["search_tasks", "搜索任务"], ["cancel_task", "请求结束任务"],
])

function ToolActivity({ name }: { name: string }) {
  return (
    <div className="tool-activity">
      <Wrench className="command-icon" aria-hidden="true" />
      <span>{toolLabels.get(name) ?? "调用工具"}</span>
      <code>{name}</code>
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
  const timeline = turn.timeline?.length ? turn.timeline : null
  const order = timeline ?? turn.activity ?? []
  const byId = new Map(commands.map(card => [card.id, card]))
  const tasksById = new Map(tasks.map(task => [task.id, task]))
  const webById = new Map(web.map(card => [card.id, card]))
  // 中断的旧轮次可能有未记录位置的卡片。新时间线中的文字已包含原有卡片前言。
  const placed = new Set(order.flatMap(item => "id" in item ? [item.id] : []))
  const items: (TimelineItem & { preamble?: string | null })[] = [...order]
  for (const { id, preamble } of commands) {
    if (!placed.has(id)) items.push({ kind: "command", id, preamble })
  }
  for (const { id } of tasks) if (!placed.has(id)) items.push({ kind: "task", id })
  for (const { id } of web) if (!placed.has(id)) items.push({ kind: "web", id })
  const legacyPartial = !order.length && turn.status === "failed" && commands.length > 0
    && commands.every(card => card.preamble == null)
  const streaming = turn.status === "streaming"
  const last = items.at(-1)
  const List = timeline ? "ol" : "ul"
  return (
    <>
      {!timeline && <ThinkingProcess key={turn.attempt ?? 1} text={turn.thinking} since={turn.thinking_started_at}
        waiting={streaming && !turn.assistant && !items.length} />}
      {legacyPartial && turn.assistant && <ReplyText text={turn.assistant} />}
      {items.length > 0 && (
        <List className={timeline ? "reply-timeline" : "command-list"}
          aria-label={timeline ? "回复过程" : web.length ? "工具调用记录" : "命令执行记录"}>
          {items.map((item, index) => {
            const active = streaming && index === items.length - 1
            if (item.kind === "thinking") {
              return <li key={`thinking-${turn.attempt ?? 1}-${index}`}>
                <ThinkingProcess text={item.text} since={item.started_at} waiting={active} />
              </li>
            }
            if (item.kind === "text") {
              return <li key={"text-" + index}><ReplyText text={item.text} streaming={active} /></li>
            }
            if (item.kind === "tool") {
              return <li key={"tool-" + index}><ToolActivity name={item.name} /></li>
            }
            const command = item.kind === "command" ? byId.get(item.id) : undefined
            const task = item.kind === "task" ? tasksById.get(item.id) : undefined
            const page = item.kind === "web" ? webById.get(item.id) : undefined
            return <li key={item.kind + item.id}>
              {!timeline && item.preamble && <ReplyText text={item.preamble} />}
              {command && <CommandActivity execution={command} />}
              {task && <TaskActivity task={task} onShow={onShow} />}
              {page && <WebActivity card={page} />}
            </li>
          })}
        </List>
      )}
      {streaming && !turn.assistant && last?.kind === "command" && byId.get(last.id)?.status !== "running"
        && <div className="thinking" role="status">正在根据命令结果回答…</div>}
      {streaming && !turn.assistant && last?.kind === "web" && !web.some(c => c.status === "running")
        && <div className="thinking" role="status">正在整理网页资料…</div>}
      {streaming && last?.kind === "tool" && <div role="status"><ReplyProgress /></div>}
      {!timeline && !legacyPartial && turn.assistant && <ReplyText text={turn.assistant} streaming={streaming} />}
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

/** 取页面可读正文。代码只读代码区，不把语言栏、行号和「已复制」提示一起复制。 */
function plainContent(block: HTMLElement): string {
  if (block.matches(".copyable-code")) {
    const code = block.querySelector<HTMLElement>('[data-streamdown="code-block-body"] code, pre code')
    return code?.innerText.replace(/\n$/, "") ?? ""
  }
  if (!block.querySelector(".copyable-code")) return block.innerText
  return Array.from(block.childNodes, node => node instanceof HTMLElement ? plainContent(node) : node.textContent)
    .filter(text => text?.trim()).join("\n\n")
}

function ReplyMessage({ turn, onTrace, children }: {
  turn: Turn
  onTrace?: () => void
  children: ReactNode
}) {
  const root = useRef<HTMLDivElement>(null)
  const items: MenuAction[] = []
  if (turn.assistant) {
    // 只取正文段落，排除思考、工具卡片、模型名称和按钮。原始 Markdown 仍直接取服务端数据。
    items.push(copyAction("复制回答", () => {
      const blocks = root.current?.querySelectorAll<HTMLElement>(".markdown")
      return blocks?.length ? Array.from(blocks, plainContent).join("\n\n") : turn.assistant
    }), { ...copyAction("复制 Markdown", turn.assistant), icon: FileText })
  }
  if (onTrace) items.push({ label: "查看对话轨迹", icon: ListTree, run: onTrace, separatorBefore: true })
  return <DesktopMenu label="回答操作" items={items}>
    <Message ref={root} className="assistant-message" aria-label="Moegal 的回复">{children}</Message>
  </DesktopMenu>
}

function AttachmentCard({ file, sessionId, provisional }: { file: UploadRef; sessionId: string | null; provisional: boolean }) {
  const account = useAccount()
  const { api } = account
  const trigger = useRef<HTMLButtonElement>(null)
  const [original, setOriginal] = useState(false)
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
  const actions: MenuAction[] = []
  const native = provisional ? [] : attachmentActions(account, sessionPath(sessionId), file)
  if (!provisional) {
    actions.push(file.media_type
      ? { label: "查看原图", icon: Image, run: () => setOriginal(true) }
      : { label: "预览", icon: Eye, run: () => trigger.current?.click() })
    actions.push(downloadAction(api.link(endpoint), file.name))
    actions.push(...native)
  }
  actions.push(copyAction("复制文件名", file.name))
  const download = !provisional && <a className="attachment-download" href={api.link(endpoint)} download={file.name}
    title={"下载 " + file.name} aria-label={"下载 " + file.name}><Download size={16} /></a>
  if (file.media_type) {
    const draft = "/uploads/drafts/" + encodeURIComponent(file.id) + "/preview"
    const label = file.image_index ? "图" + file.image_index + "：" : ""
    return <DesktopMenu label="图片操作" items={actions}><div className="message-attachment image-attachment">
      <ImageThumbnail file={file} endpoint={provisional ? draft : endpoint + "/preview"} imageMenu={native}
        fallback={provisional ? endpoint + "/preview" : undefined}
        caption={<span className="attachment-details image-attachment-footer">
          <span className="attachment-name" title={label + file.name}>{label}{file.name}</span>
          <span className="attachment-meta">{file.width}×{file.height} · {fileSize(file.size)}</span>
        </span>} />
      {download}
      {original && !provisional && <OriginalImage file={file} endpoint={endpoint} imageMenu={native}
        onClose={() => setOriginal(false)} />}
    </div></DesktopMenu>
  }
  return <DesktopMenu label="附件操作" items={actions}><div className="message-attachment file-attachment">
    <FilePreview triggerRef={trigger} file={file} endpoint={provisional ? undefined : endpoint}>{details}</FilePreview>
    {download}
  </div></DesktopMenu>
}

export function ChatThread({
  sessionId, turns, provisionalTurnId, preview, unattachedTasks, onShowTask, onRetry, canRetry, onAppend, onTrace,
}: ThreadProps) {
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
                    <DesktopMenu label="提问操作" items={[
                      copyAction("复制消息", turn.user),
                      { label: "放入输入框", icon: ClipboardPenLine, run: () => onAppend(turn.user) },
                    ]}>
                      <Bubble variant="tinted" align="end" className="user-bubble">
                        <BubbleContent>{turn.user}</BubbleContent>
                      </Bubble>
                    </DesktopMenu>
                    <CopyButton label="复制提问" text={turn.user} />
                  </>}
                </Message>}
                <ReplyMessage turn={turn} onTrace={onTrace}>
                  <div className="assistant-byline">
                    <Monogram size="avatar" />Moegal
                    <span className="reply-model">{replyModelLabel(turn.model, label(turn.model))}{turn.task_update && " | 任务更新"}</span>
                  </div>
                  <MessageContent>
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
                </ReplyMessage>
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
