import { useContext, useId, useRef, useState, type KeyboardEvent, type ReactNode, type RefObject } from "react"
import { ArrowUp, ListEnd, LoaderCircle, Minimize2, Square, Trash2, Undo2, X } from "lucide-react"

import { InputGroup, InputGroupAddon, InputGroupButton, InputGroupTextarea } from "@/components/ui/input-group"
import { fileSize, ImageThumbnail, numberedAttachments, useTransfers } from "@/workspaces/uploads"
import { executionNames, useAccount, type ExecutionEnvironment } from "@/auth/session"
import { replyModelLabel } from "@/models/effort"
import { ChatModelLabel } from "@/models/use-model-catalog"
import type { QueuedMessage, UploadRef } from "./session"

export function MessageQueue({ messages, onCancel, inputRef }: {
  messages: QueuedMessage[]
  onCancel: (id: string, restore: boolean) => Promise<boolean>
  inputRef: RefObject<HTMLTextAreaElement | null>
}) {
  const [pending, setPending] = useState<Set<string>>(new Set())
  const label = useContext(ChatModelLabel)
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
          <span className="queued-content">
            <span className="queued-text">{item.user} {item.attachments?.map(f => (f.image_index ? "图" + f.image_index + "：" : "") + f.name + (f.deleted ? "（已删除）" : "")).join("、")}</span>
            <small>{replyModelLabel(item.model, label(item.model))}</small>
          </span>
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
  attachments: UploadRef[]
  setAttachments: (change: (items: UploadRef[]) => UploadRef[]) => void
  busy: boolean
  submitting: boolean
  canStop: boolean
  canCompact: boolean
  onCompact: () => Promise<void>
  stopping: boolean
  onStop: () => void
  hasModel: boolean
  supportsImages: boolean
  sessionId: string | null
  workspaceId: string | null
  environment?: ExecutionEnvironment
  children: ReactNode
  contextUsage: ReactNode
  inputRef: RefObject<HTMLTextAreaElement | null>
  onDraft: (text: string) => void
  onSend: () => void
}

export function ChatComposer({
  draft, attachments, setAttachments, busy, submitting, canStop, canCompact, onCompact, stopping, hasModel,
  supportsImages, sessionId, workspaceId, environment, children, contextUsage, inputRef, onDraft, onSend, onStop,
}: ComposerProps) {
  const { request } = useAccount()
  const uploads = useTransfers("/uploads/drafts", {
    workspaceId, environment,
    received: (f, later) => setAttachments(items => {
      const at = items.findIndex(item => later.includes(item.id))
      return at < 0 ? [...items, f] : [...items.slice(0, at), f, ...items.slice(at)]
    }),
  })
  const hasContent = Boolean(draft.trim() || attachments.length)
  // 上传时已确定存储位置，切换目标后不把原件静默转存到另一环境。
  const misplaced = environment && attachments.find(f => f.execution_environment && f.execution_environment !== environment)
  const imageCount = attachments.filter(f => !!f.media_type).length
  const attachmentError = misplaced?.execution_environment
    ? `「${misplaced.name}」已上传到${executionNames[misplaced.execution_environment]}。请切回原位置，或移除后重新上传。`
    : attachments.find(f => f.image_error)?.image_error
      || (imageCount > 12 ? "每条消息最多发送 12 张图片。" : imageCount && !supportsImages ? "当前模型不支持图片输入，请切换到视觉模型。" : "")
  const composing = useRef(false)
  const toolbarId = useId()
  const [dismissed, setDismissed] = useState(false)
  const [requesting, setRequesting] = useState(false)
  const [error, setError] = useState("")
  const menu = !attachments.length && !uploads.busy && !dismissed && draft.startsWith("/") && "/compact".startsWith(draft.toLowerCase())
  const commandDisabled = !hasModel || !canCompact || requesting || submitting || stopping
  async function selectCommand() {
    if (commandDisabled) return
    setRequesting(true)
    setError("")
    const field = inputRef.current
    try {
      await onCompact()
      if (field?.isConnected && document.activeElement === document.body) field.focus({ preventScroll: true })
    } catch {
      setError("暂时无法确认压缩请求，请重试。")
    } finally {
      setRequesting(false)
    }
  }
  const compositionEndedAt = useRef(-Infinity)
  const showStop = !hasContent && !uploads.busy && (canStop || stopping)

  function onKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    // Some IMEs end composition just before dispatching the confirming Enter.
    if (composing.current || event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229
      || performance.now() - compositionEndedAt.current < 30) return
    if (menu && event.key === "Escape") {
      event.preventDefault()
      setDismissed(true)
      return
    }
    if (event.key !== "Enter" || event.shiftKey) return
    event.preventDefault()
    event.currentTarget.form?.requestSubmit()
  }

  return (
    <form onDragOver={uploads.drag} onDragLeave={uploads.leave} onDrop={uploads.drop}
      className={uploads.dragging ? "composer-form file-drop-active" : "composer-form"} aria-label="发送聊天消息" onSubmit={event => {
      event.preventDefault()
      if (menu) void selectCommand()
      else if (!submitting && hasModel && hasContent && !uploads.busy && !attachmentError) onSend()
    }}>
      {error && <p className="chat-notice" role="alert">{error}</p>}
      {attachmentError && <p className="chat-notice" role="alert">{attachmentError}</p>}
      {menu && <div id={toolbarId} className="slash-menu" role="toolbar" aria-label="聊天命令">
        <button type="button" disabled={commandDisabled} onClick={() => void selectCommand()}>
          <Minimize2 size={16} aria-hidden="true" /><span>压缩上下文</span><code>/compact</code>
        </button>
      </div>}
      {uploads.dropNotice}
      {uploads.status}
      {attachments.length > 0 && <div className="upload-chips draft-attachments">{(uploads.busy
        ? attachments.map(f => ({ ...f, image_index: undefined }))
        : numberedAttachments(attachments)).map(f => {
        const remove = () => {
          setAttachments(items => items.filter(item => item.id !== f.id))
          void request("/uploads/drafts/" + f.id, { method: "DELETE" }).catch(() => {})
        }
        const label = (f.image_index ? "图" + f.image_index + "：" : "") + f.name
        return f.media_type ? <div className="draft-image" key={f.id}>
          <ImageThumbnail file={f} endpoint={"/uploads/drafts/" + f.id + "/preview"}
            fallback={sessionId ? "/sessions/" + sessionId + "/uploads/" + f.id + "/preview" : undefined} />
          <div className="draft-image-caption">
            <span title={label}>{label}</span>
            <small>{fileSize(f.size)}</small>
          </div>
          <button className="draft-image-remove" type="button" aria-label={"移除 " + f.name} onClick={remove}><X size={14} /></button>
        </div> : <span className="upload-chip" key={f.id}>
          <span>{f.name} · {fileSize(f.size)}</span><button type="button" aria-label={"移除 " + f.name} onClick={remove}>×</button>
        </span>
      })}</div>}
      <InputGroup className="composer">
        <InputGroupTextarea
          ref={inputRef}
          aria-label="消息"
          aria-controls={menu ? toolbarId : undefined}
          placeholder="给 Moegal 发消息…"
          rows={1}
          value={draft}
          onChange={event => { setDismissed(false); setError(""); onDraft(event.target.value) }}
          onCompositionStart={() => { composing.current = true }}
          onCompositionEnd={() => {
            composing.current = false
            compositionEndedAt.current = performance.now()
          }}
          onKeyDown={onKeyDown}
          onPaste={event => {
            const clipboard = event.clipboardData
            if (!clipboard) return
            const files = Array.from(clipboard.files).filter(f => f.type.startsWith("image/"))
            if (!files.length) {
              for (const item of Array.from(clipboard.items)) {
                if (item.kind === "file" && item.type.startsWith("image/")) {
                  const file = item.getAsFile()
                  if (file) files.push(file)
                }
              }
            }
            if (files.length) { uploads.paste(files); if (!clipboard.getData("text/plain")) event.preventDefault() }
          }}
        />
        <InputGroupAddon align="block-end" className="composer-tools">
          {children}
          {contextUsage}
          {uploads.button}
          {showStop ? <InputGroupButton type="button" size="icon-sm" className="send-button"
            aria-label={stopping ? "正在中止" : "中止当前聊天"} title={stopping ? "正在中止" : "中止当前聊天"}
            disabled={stopping} onClick={onStop}>
            {stopping ? <LoaderCircle className="spinner" /> : <Square size={15} fill="currentColor" />}
          </InputGroupButton> : <InputGroupButton
            type="submit" size="icon-sm" className="send-button" aria-label={menu ? "执行当前命令" : "发送消息"}
            title={menu ? "压缩上下文" : busy ? "加入待发送队列" : "发送消息"} disabled={menu ? commandDisabled : submitting || uploads.busy || !hasContent || !hasModel || !!attachmentError}
          >
            {submitting ? <LoaderCircle className="spinner" /> : busy || canStop ? <ListEnd /> : <ArrowUp />}
          </InputGroupButton>}
        </InputGroupAddon>
      </InputGroup>
    </form>
  )
}
