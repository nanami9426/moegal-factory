import { useEffect, useRef, useState, type CSSProperties, type DragEvent, type ReactNode } from "react"
import { createPortal } from "react-dom"
import { isTauri } from "@tauri-apps/api/core"
import "./uploads.css"
import { Copy, Download, Eye, FilePlus2, Paperclip, RotateCcw, Trash2, X } from "lucide-react"
import { useAccount, type ExecutionEnvironment } from "@/auth/session"
import type { UploadRef } from "@/chat/session"
import { DesktopMenu, copyAction, downloadAction, type MenuAction } from "@/components/ui/context-menu"
import { FilePreview } from "./file-preview"
import { fileSize } from "./preview-formats"
import { joinPath } from "./workspace-files"
import { attachmentActions } from "@/desktop/native-files"

export { fileSize }

interface Transfer {
  key: string
  file: File
  progress: number
  error?: string
  environment?: ExecutionEnvironment
  directory?: string
}

type Destination = { workspaceId?: string | null; environment?: ExecutionEnvironment } & (
  | { directory?: undefined; showLabel?: boolean; received: (ref: UploadRef, laterIds: string[]) => void }
  | { directory: string; received: () => void }
)

/**
 * 以原始文件流上传草稿、上传原件或直接向指定目录添加文件。
 *
 * Args:
 *   endpoint: 上传接口地址。
 *   destination: 预期环境、项目或目录及上传成功后的回调。目录上传没有原件 ID。
 */
export function useTransfers(endpoint: string, destination: Destination) {
  const { workspaceId, environment, directory } = destination
  const { api } = useAccount()
  const [transfers, setTransfers] = useState<Transfer[]>([])
  const [dragging, setDragging] = useState(false)
  const [dropError, setDropError] = useState("")
  const endDrag = () => setDragging(false)
  const requests = useRef(new Map<string, XMLHttpRequest>())
  const picker = useRef<HTMLInputElement>(null)
  const order = useRef<string[]>([])
  const completed = useRef(new Map<string, string>())
  useEffect(() => {
    const pending = requests.current
    return () => { for (const req of pending.values()) req.abort(); pending.clear(); order.current = []; completed.current.clear() }
  }, [])
  function clearFinishedOrder() {
    if (order.current.every(key => completed.current.has(key))) {
      order.current = []
      completed.current.clear()
    }
  }
  function remove(key: string) {
    requests.current.get(key)?.abort()
    requests.current.delete(key)
    completed.current.delete(key)
    order.current = order.current.filter(item => item !== key)
    setTransfers(items => items.filter(item => item.key !== key))
    clearFinishedOrder()
  }
  function start(file: File, key = crypto.randomUUID() as string, target = environment, folder = directory) {
    if (folder == null && !order.current.includes(key)) order.current.push(key)
    const entry = { key, file, progress: 0, environment: target, directory: folder }
    setTransfers(items => [...items.filter(item => item.key !== key), entry])
    const update = (change: Partial<Transfer>) => setTransfers(items => items.map(t => t.key === key ? { ...t, ...change } : t))
    if (!environment) { update({ error: "尚未确认上传位置，请稍后重试。" }); return }
    if (target !== environment) { update({ error: "上传位置已改变，请切回原位置或移除后重新上传。" }); return }
    if (environment === "sandbox" && file.size > 32 * 1024 ** 2) {
      update({ error: "云端单文件上限为 32 MiB。" })
      return
    }
    const query = new URLSearchParams({ size: String(file.size) })
    // 上传期间切换目录不改变目标，重试也写回选择文件时的目录。
    if (folder != null) query.set("path", joinPath(folder, file.name))
    else query.set("name", file.name)
    if (workspaceId) query.set("workspace_id", workspaceId)
    // 让服务端在写入前核对位置，避免另一个标签页切换偏好后误传到另一端。
    query.set("execution_environment", environment)
    const req = api.upload(endpoint + "?" + query, key)
    requests.current.set(key, req)
    req.responseType = "json"
    req.upload.onprogress = e => { if (e.lengthComputable) update({ progress: Math.round(e.loaded * 100 / e.total) }) }
    req.onerror = () => { requests.current.delete(key); update({ error: "上传中断。" }) }
    req.onload = () => {
      requests.current.delete(key)
      if (req.status >= 200 && req.status < 300 && destination.directory != null) {
        destination.received()
        setTransfers(items => items.filter(item => item.key !== key))
      } else if (req.status >= 200 && req.status < 300 && typeof req.response?.id === "string") {
        const index = order.current.indexOf(key)
        if (index < 0) return
        // 成功的原件立即持久化到标签页，较早的上传完成时插到较晚的原件之前。
        // 即使其他上传尚未完成就刷新，已上传的草稿也不会丢失。
        const later = order.current.slice(index + 1).flatMap(id => completed.current.get(id) ?? [])
        completed.current.set(key, req.response.id)
        destination.received(req.response, later)
        setTransfers(items => items.filter(item => item.key !== key))
        clearFinishedOrder()
      } else update({ error: typeof req.response?.detail === "string" ? req.response.detail : "上传失败。" })
    }
    // 直接让浏览器发送 File，避免把大型模型读入 JS 内存。沿用 XHR 默认的无限超时。
    req.send(file)
  }
  const drop = (event: DragEvent): boolean => {
    if (!event.dataTransfer.types.includes("Files")) return false
    event.preventDefault()
    event.stopPropagation()
    setDragging(false)
    // 拖入文件夹时 WebView2 也可能给出一个大小为零的 File，先检查整批，避免部分误传。
    const files = Array.from(event.dataTransfer.files)
    if (!files.length || Array.from(event.dataTransfer.items ?? []).some(item => item.webkitGetAsEntry?.()?.isDirectory)) {
      setDropError("暂不支持拖入文件夹，请选择其中的文件。")
      return false
    }
    setDropError("")
    for (const file of files) start(file)
    return true
  }
  const drag = (event: DragEvent) => {
    if (!event.dataTransfer.types.includes("Files")) return
    event.preventDefault()
    event.stopPropagation()
    event.dataTransfer.dropEffect = "copy"
    if (isTauri()) setDragging(true)
  }
  const leave = (event: DragEvent) => {
    if (!(event.relatedTarget instanceof Node && event.currentTarget.contains(event.relatedTarget))) endDrag()
  }
  const location = environment === "sandbox" ? "云端" : environment === "windows" ? "本机" : "位置未确认"
  const target = directory != null ? "当前目录" : endpoint === "/uploads/drafts" ? "当前对话" : "上传原件"
  const pick = () => picker.current?.click()
  return {
    busy: transfers.length > 0, drop, pick, drag, leave, dragging, endDrag,
    paste: (files: File[]) => { for (const file of files) start(file) },
    dropNotice: dragging ? <div className="file-drop-status" role="status">松开以添加到{target} · {location}</div>
      : dropError && <div className="file-drop-status" role="alert">{dropError}
        <button type="button" aria-label="关闭拖入提示" onClick={() => setDropError("")}><X size={15} /></button>
      </div>,
    button: <>
      {/* 确认目标后才挂载文件选择器，位置改变时使旧的选择操作失效。 */}
      {environment && <input key={directory ?? workspaceId ?? environment} hidden ref={picker} type="file" multiple
        aria-label={directory == null ? "选择上传文件" : "选择要添加的文件"} onChange={e => {
          for (const file of Array.from(e.target.files ?? [])) start(file)
          e.target.value = ""
        }} />}
      {directory != null ? <button type="button" onClick={pick} title="上传到当前目录">
        <FilePlus2 size={16} />添加文件
      </button> : <button className={destination.showLabel ? undefined : "rail-icon upload-trigger"}
        type="button" disabled={!environment}
        title={environment ? "上传文件" : "尚未确认上传位置"} aria-label="上传文件"
        onClick={pick}><Paperclip size={17} />{destination.showLabel && "上传文件"}</button>}
    </>,
    status: transfers.length > 0 && <div className="upload-chips" aria-live="polite">{transfers.map(t =>
      <span className="upload-chip" key={t.key}><span>{joinPath(t.directory ?? "", t.file.name)} · {fileSize(t.file.size)} · {t.error ?? t.progress + "%"}</span>
        {t.error && <button type="button" title="重试上传" onClick={() => start(t.file, t.key, t.environment, t.directory)}><RotateCcw size={14} /></button>}
        <button type="button" aria-label={"移除 " + t.file.name} onClick={() => remove(t.key)}><X size={14} /></button></span>)}</div>,
  }
}

export function numberedAttachments(files: UploadRef[]): UploadRef[] {
  let number = 0
  return files.map(f => f.media_type ? { ...f, image_index: ++number } : f)
}

function useImagePreview(
  request: typeof fetch, endpoint: string, fallback: string | undefined,
  active: boolean, expanded: boolean, retry: number,
) {
  const [preview, setPreview] = useState({ url: "", failed: false })
  useEffect(() => {
    setPreview({ url: "", failed: false })
    if (!active) return
    const controller = new AbortController()
    let objectUrl = ""
    const suffix = expanded ? "?full=true" : ""
    async function load() {
      let response = await request(endpoint + suffix, { signal: controller.signal })
      if (!response.ok && fallback) response = await request(fallback + suffix, { signal: controller.signal })
      if (!response.ok || !response.headers.get("content-type")?.startsWith("image/")) throw new Error()
      const blob = await response.blob()
      if (controller.signal.aborted) return
      objectUrl = URL.createObjectURL(blob)
      setPreview({ url: objectUrl, failed: false })
    }
    void load().catch(() => { if (!controller.signal.aborted) setPreview({ url: "", failed: true }) })
    return () => { controller.abort(); if (objectUrl) URL.revokeObjectURL(objectUrl) }
  }, [active, expanded, endpoint, fallback, request, retry])
  return preview
}

export function ImageThumbnail({ file, endpoint, fallback, caption, imageMenu }: {
  file: UploadRef; endpoint: string; fallback?: string; caption?: ReactNode
  imageMenu?: readonly MenuAction[]
}) {
  const { request } = useAccount()
  const [open, setOpen] = useState(false)
  const [retry, setRetry] = useState(0)
  const { url, failed } = useImagePreview(request, endpoint, fallback, !file.deleted, false, retry)
  const full = useImagePreview(request, endpoint, fallback, open && !file.deleted, true, retry)
  useEffect(() => {
    if (!open) return
    function key(e: KeyboardEvent) { if (e.key === "Escape") setOpen(false) }
    window.addEventListener("keydown", key)
    return () => window.removeEventListener("keydown", key)
  }, [open])
  const label = file.image_index ? "图" + file.image_index : "图片"
  const ratio = file.width && file.height ? Math.min(2.3, Math.max(.8, file.width / file.height)) : 4 / 3
  return <>
    <button type="button" className="image-preview-trigger" style={{ "--preview-ratio": ratio } as CSSProperties}
      aria-label={(failed ? "重新加载" : "查看") + label + " " + file.name}
      disabled={!url && !failed} onClick={() => failed ? setRetry(n => n + 1) : setOpen(true)}>
      <span className="image-thumbnail">
        {url ? <img src={url} alt={label + " " + file.name} /> : <small>{failed ? "重试预览" : "加载图片…"}</small>}
      </span>
      {caption}
    </button>
    {open && createPortal(<div className="image-preview-overlay" role="dialog" aria-modal="true" aria-label={label + " " + file.name}
      onClick={() => setOpen(false)}>
      <button type="button" className="image-preview-close" aria-label="关闭图片预览" onClick={() => setOpen(false)}>×</button>
      <DesktopMenu label="图片操作" items={imageMenu ?? []}>
        <img src={full.url || url} alt={label + " " + file.name} onClick={e => e.stopPropagation()} />
      </DesktopMenu>
    </div>, document.body)}
  </>
}

export function UploadManager({ base, revision, environment, onDragOver, onDragLeave, onDrop, onCopy, menu }: {
  base: string
  revision: string
  environment: ExecutionEnvironment
  onDragOver: (event: DragEvent) => void
  onDragLeave: (event: DragEvent) => void
  onDrop: (event: DragEvent) => void
  onCopy: (file: UploadRef) => void
  menu: readonly MenuAction[]
}) {
  const { request } = useAccount()
  const [items, setItems] = useState<UploadRef[] | null>(null)
  const [error, setError] = useState("")
  const [reload, setReload] = useState(0)
  const [deleting, setDeleting] = useState<string | null>(null)
  useEffect(() => {
    const abort = new AbortController()
    request(base, { signal: abort.signal, cache: "no-store" }).then(async response => {
      if (!response.ok) throw new Error()
      const list: UploadRef[] = await response.json()
      if (!abort.signal.aborted) {
        setItems(list.filter(file => !file.execution_environment || file.execution_environment === environment))
        setError("")
      }
    }).catch(() => { if (!abort.signal.aborted) setError("暂时无法读取上传文件。") })
    return () => abort.abort()
  }, [request, base, revision, reload, environment])
  async function remove(item: UploadRef) {
    try {
      const response = await request(base + "/" + item.id, { method: "DELETE" })
      if (!response.ok) throw new Error()
      setDeleting(null)
      setReload(n => n + 1)
      window.dispatchEvent(new Event("moegal-upload-deleted"))
    } catch { setError("删除失败，请重试。") }
  }
  return <DesktopMenu label="上传原件目录" items={menu}>
    <section className="file-body upload-manager" onDragOver={onDragOver} onDragLeave={onDragLeave} onDrop={onDrop}>
      {error && <p role="alert">{error}</p>}
      {!error && !items && <p role="status">正在读取…</p>}
      {!error && items?.length === 0 && <p>暂无上传文件</p>}
      <ul>{items?.map(item => <OriginalRow key={item.id} item={item} base={base}
        onCopy={() => onCopy(item)} deleting={deleting === item.id} confirm={() => setDeleting(item.id)}
        cancel={() => setDeleting(null)} remove={() => void remove(item)} />)}</ul>
    </section>
  </DesktopMenu>
}

function OriginalRow({ item, base, onCopy, deleting, confirm, cancel, remove }: {
  item: UploadRef
  base: string
  onCopy: () => void
  deleting: boolean
  confirm: () => void
  cancel: () => void
  remove: () => void
}) {
  const account = useAccount()
  const endpoint = base + "/" + item.id
  const href = account.api.link(endpoint)
  const preview = useRef<HTMLButtonElement>(null)
  const native = attachmentActions(account, base, item)
  // 原件只能走附件 ID 接口。右键删除也只展开现有的二次确认按钮。
  const menu: MenuAction[] = [
    { label: "预览", icon: Eye, run: () => preview.current?.click() },
    downloadAction(href, item.name, "下载原件"),
    ...native,
    copyAction("复制文件名", item.name),
  ]
  if (!deleting) {
    menu.push(
      { label: "复制到工作区", icon: Copy, run: onCopy, separatorBefore: true },
      { label: "删除原件", icon: Trash2, danger: true, run: confirm },
    )
  }
  return <DesktopMenu label="原件操作" items={menu}>
    <li>
      <FilePreview file={item} endpoint={endpoint} triggerRef={preview} imageMenu={native}>
        <span>{item.name}<small>{fileSize(item.size)} · 原件</small></span>
      </FilePreview>
      <a className="rail-icon" href={href} download={item.name}
        aria-label={"下载 " + item.name} title="下载原件"><Download size={16} /></a>
      {deleting ? <>
        <button type="button" onClick={remove}>确认删除</button>
        <button type="button" onClick={cancel}>取消</button>
      </> : <>
        <button className="rail-icon" type="button" aria-label={"复制 " + item.name}
          title="复制到工作区" onClick={onCopy}><Copy size={16} /></button>
        <button className="rail-icon" type="button" title="删除原件" aria-label={"删除 " + item.name}
          onClick={confirm}><Trash2 size={16} /></button>
      </>}
    </li>
  </DesktopMenu>
}
