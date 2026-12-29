import { useEffect, useState, type ReactNode, type Ref } from "react"
import { Dialog } from "@base-ui/react/dialog"
import { FileText, X } from "lucide-react"

import { useAccount } from "@/auth/session"
import { DesktopMenu, type MenuAction } from "@/components/ui/context-menu"
import { fileSize, previewFormat, usesImagePreview, type OfficePreviewResult } from "./preview-formats"
import { fileError } from "./workspace-files"

type Preview =
  | { kind: "text"; text: string; truncated: boolean }
  | { kind: "office"; html: string }
  | { kind: "pdf" | "image" | "audio" | "video"; url: string }
  | { kind: "notice"; message: string }

const textLimit = 1024 * 1024
const binaryLimit = 32 * 1024 * 1024
const tooLarge = "此文件超过 32 MiB 预览上限，请下载后查看。"
const unsupported = "暂不支持此文件格式的预览。"
const failed = "无法预览此文件，请检查原件或重新打开预览。"

/**
 * 将解析器生成的 HTML 片段放入只读预览页。
 *
 * Args:
 *   fragment: Office 文档的正文，可包含内嵌图片和表格。
 */
async function officeDocument(fragment: string): Promise<string> {
  const { default: DOMPurify } = await import("dompurify")
  const clean = DOMPurify.sanitize(fragment, {
    ALLOWED_TAGS: ["article", "section", "div", "p", "span", "h1", "h2", "h3", "h4", "h5", "h6",
      "br", "hr", "strong", "b", "em", "i", "u", "s", "sup", "sub", "pre", "code", "blockquote",
      "ul", "ol", "li", "table", "caption", "thead", "tbody", "tfoot", "tr", "td", "th",
      "colgroup", "col", "figure", "figcaption", "img"],
    ALLOWED_ATTR: ["style", "alt", "src", "colspan", "rowspan", "start", "width", "height"],
    ALLOW_DATA_ATTR: false,
  })
  return `<!doctype html><html><head><meta charset="utf-8">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <style>
      body { margin: clamp(12px,3vw,32px); font: 16px/1.6 system-ui,sans-serif; color: #29232c; overflow-wrap: anywhere; }
      table { border-collapse: collapse; }
      td, th { border: 1px solid #d8d3dc; padding: 4px 8px; }
      img { max-width: 100%; height: auto; }
    </style></head><body>${clean}</body></html>`
}

/**
 * 原件接口可能不支持 Range。即使没有 Content-Length，也限制读取量并取消剩余响应。
 *
 * Args:
 *   response: 下载接口的成功响应。
 *   text: 文本允许截断，其他格式必须完整读取。
 */
async function previewBytes(response: Response, text: boolean): Promise<Blob> {
  const limit = text ? textLimit + 1 : binaryLimit
  const reader = response.body?.getReader()
  if (!reader) return new Blob()
  const chunks: BlobPart[] = []
  let size = 0
  try {
    if (!text && Number(response.headers.get("content-length")) > limit) throw new RangeError(tooLarge)
    while (true) {
      const { value, done } = await reader.read()
      if (done) break
      if (size + value.length > limit && !text) throw new RangeError(tooLarge)
      chunks.push(value.slice(0, limit - size))
      size += value.length
      if (text && size >= limit) break
    }
    return new Blob(chunks)
  } finally {
    void reader.cancel().catch(() => {})
  }
}

async function readTextPreview(blob: Blob, size: number | null): Promise<Extract<Preview, { kind: "text" }>> {
  const bytes = new Uint8Array(await blob.slice(0, textLimit).arrayBuffer())
  let encoding = "utf-8"
  if (bytes[0] === 255 && bytes[1] === 254) encoding = "utf-16le"
  if (bytes[0] === 254 && bytes[1] === 255) encoding = "utf-16be"
  const truncated = blob.size > textLimit || (size ?? 0) > textLimit
  // 达到上限时丢弃末尾被截断的半个字符。
  return { kind: "text", text: new TextDecoder(encoding).decode(bytes, { stream: truncated }), truncated }
}

interface PreviewSource {
  file: { name: string; size: number | null; media_type?: string | null }
  endpoint?: string
  original?: boolean
  imageMenu?: readonly MenuAction[]
}

/**
 * 仅在弹窗打开期间读取当前附件，关闭时释放下载请求、解析线程和临时地址。
 *
 * Args:
 *   file: 显示名称和已知的文件字节数。
 *   endpoint: 文件预览地址，消息待确认时为空。
 *   original: 上传原件需要拼接单独的图片预览路径。
 */
function PreviewContent({ file, endpoint, original, imageMenu }: PreviewSource) {
  const { name, size, media_type: mediaType } = file
  const image = usesImagePreview(file)
  const { request } = useAccount()
  const [preview, setPreview] = useState<Preview | null>(null)
  useEffect(() => {
    const format = image ? { kind: "image", mime: "image/png" } as const : previewFormat(name)
    const notice = (message: string) => setPreview({ kind: "notice", message })
    if (format.kind === "unsupported") { notice(unsupported); return }
    if (!endpoint) { notice("正在发送文件…"); return }
    if (format.kind !== "text" && size != null && size > binaryLimit) { notice(tooLarge); return }
    if (format.kind === "pdf" && !navigator.pdfViewerEnabled) {
      notice("当前浏览器不支持 PDF 预览。")
      return
    }
    setPreview(null)
    const controller = new AbortController()
    let url: string | undefined
    let worker: Worker | undefined
    const load = async (path: string): Promise<void> => {
      const partial = format.kind === "text" && size != null && size > textLimit
      const response = await request(path, {
        signal: controller.signal, cache: "no-store",
        headers: partial ? { Range: "bytes=0-" + (textLimit - 1) } : undefined,
      })
      if (!response.ok) {
        const message = await fileError(response, response.status === 413 ? tooLarge : failed)
        if (!controller.signal.aborted) notice(message)
        return
      }
      const blob = await previewBytes(response, format.kind === "text")
      if (controller.signal.aborted) return
      if (format.kind === "office") {
        worker = new Worker(new URL("./office-preview.worker.ts", import.meta.url), { type: "module" })
        worker.onmessage = async ({ data }: MessageEvent<OfficePreviewResult>) => {
          worker?.terminate()
          if (controller.signal.aborted) return
          if ("failed" in data) { notice(failed); return }
          try {
            const html = await officeDocument(data.html)
            if (!controller.signal.aborted) setPreview({ kind: "office", html })
          } catch {
            if (!controller.signal.aborted) notice(failed)
          }
        }
        worker.onerror = () => { worker?.terminate(); if (!controller.signal.aborted) notice(failed) }
        worker.postMessage({ file: blob, extension: format.extension })
      } else if (format.kind === "text") {
        const text = await readTextPreview(blob, size)
        if (!controller.signal.aborted) setPreview(text)
      } else if ("mime" in format) {
        if (format.kind === "pdf" && await blob.slice(0, 5).text() !== "%PDF-") {
          if (!controller.signal.aborted) notice(failed)
          return
        }
        if (controller.signal.aborted) return
        const mime = image && !original && mediaType && /^image\/(jpeg|png|webp|gif)$/i.test(mediaType)
          ? mediaType : image && response.headers.get("content-type") === "image/jpeg" ? "image/jpeg" : format.mime
        url = URL.createObjectURL(blob.slice(0, blob.size, mime))
        setPreview({ kind: format.kind, url })
      }
    }
    void load(image && original ? endpoint + "/preview?full=true" : endpoint).catch(error => {
      if (!controller.signal.aborted) notice(error instanceof RangeError ? tooLarge : failed)
    })
    return () => { controller.abort(); worker?.terminate(); if (url) URL.revokeObjectURL(url) }
  }, [endpoint, name, size, mediaType, original, image, request])

  const mediaError = () => setPreview({ kind: "notice", message: "此文件损坏或当前浏览器不支持该格式。" })
  if (!preview || preview.kind === "notice") return <div className="file-preview-status" role="status">
    <FileText aria-hidden="true" /><span>{preview?.message ?? "正在加载预览…"}</span>
  </div>
  switch (preview.kind) {
    case "text": return <div className="file-preview-text">
      {preview.truncated && <small>仅显示前 1 MiB 内容</small>}<pre>{preview.text}</pre>
    </div>
    case "office": return <iframe title={name} sandbox="" srcDoc={preview.html} />
    case "pdf": return <object aria-label={name} data={preview.url} type="application/pdf">
      <div className="file-preview-status">当前浏览器不支持 PDF 预览。</div>
    </object>
    case "image": return <DesktopMenu label="图片操作" items={imageMenu ?? []}>
      <img alt={name} src={preview.url} onError={mediaError} />
    </DesktopMenu>
    case "video": return <video aria-label={name} src={preview.url} controls playsInline onError={mediaError} />
    case "audio": return <audio aria-label={name} src={preview.url} controls onError={mediaError} />
  }
}

export function FilePreview({ file, endpoint, original = true, children, label, triggerRef, imageMenu }: PreviewSource & {
  children: ReactNode; label?: string; triggerRef?: Ref<HTMLButtonElement>
}) {
  const [open, setOpen] = useState(false)
  return <Dialog.Root open={open} onOpenChange={setOpen}>
    <Dialog.Trigger ref={triggerRef} className="file-preview-trigger" aria-label={label ?? "预览 " + file.name}>
      {children}
    </Dialog.Trigger>
    <PreviewDialog file={file} endpoint={endpoint} original={original} imageMenu={imageMenu} open={open} />
  </Dialog.Root>
}

/** 右键查看原图时按附件 ID 加载原始字节，普通左键继续使用最长边 2048 的预览。 */
export function OriginalImage({ file, endpoint, onClose, imageMenu }: PreviewSource & { onClose: () => void }) {
  return <Dialog.Root open onOpenChange={open => { if (!open) onClose() }}>
    <PreviewDialog file={file} endpoint={endpoint} original={false} imageMenu={imageMenu} open />
  </Dialog.Root>
}

function PreviewDialog({ open, ...source }: PreviewSource & { open: boolean }) {
  const { file } = source
  return <Dialog.Portal>
    <Dialog.Backdrop className="modal-backdrop" />
    <Dialog.Popup className="file-preview-dialog" aria-describedby={undefined}>
      <header>
        <div><Dialog.Title>{file.name}</Dialog.Title>{file.size != null && <small>{fileSize(file.size)}</small>}</div>
        <Dialog.Close className="rail-icon" aria-label="关闭文件预览"><X size={18} /></Dialog.Close>
      </header>
      <div className="file-preview-body">{open && <PreviewContent {...source} />}</div>
    </Dialog.Popup>
  </Dialog.Portal>
}
