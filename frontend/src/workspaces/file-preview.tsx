import { useEffect, useState, type ReactNode } from "react"
import { Dialog } from "@base-ui/react/dialog"
import { FileText, X } from "lucide-react"

import { useAccount } from "@/auth/session"
import { previewFormat, type OfficePreviewResult } from "./preview-formats"
import { fileSize } from "./uploads"
import type { UploadRef } from "@/chat/session"

type Preview =
  | { kind: "text"; text: string; truncated: boolean }
  | { kind: "office"; html: string }
  | { kind: "pdf" | "image" | "audio" | "video"; url: string }
  | { kind: "notice"; message: string }

const textLimit = 1024 * 1024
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

async function readTextPreview(blob: Blob): Promise<Extract<Preview, { kind: "text" }>> {
  const bytes = new Uint8Array(await blob.slice(0, textLimit).arrayBuffer())
  let encoding = "utf-8"
  if (bytes[0] === 255 && bytes[1] === 254) encoding = "utf-16le"
  if (bytes[0] === 254 && bytes[1] === 255) encoding = "utf-16be"
  const truncated = blob.size > textLimit
  // 达到上限时丢弃末尾被截断的半个字符。
  return { kind: "text", text: new TextDecoder(encoding).decode(bytes, { stream: truncated }), truncated }
}

/**
 * 仅在弹窗打开期间读取当前附件，关闭时释放下载请求、解析线程和临时地址。
 *
 * Args:
 *   name: 原件名称，用于选择预览格式。
 *   endpoint: 会话中的原件地址，消息待确认时为空。
 */
function PreviewContent({ name, endpoint }: { name: string; endpoint?: string }) {
  const { request } = useAccount()
  const [preview, setPreview] = useState<Preview | null>(null)
  useEffect(() => {
    const format = previewFormat(name)
    const notice = (message: string) => setPreview({ kind: "notice", message })
    if (format.kind === "unsupported") { notice(unsupported); return }
    if (!endpoint) { notice("正在发送文件…"); return }
    if (format.kind === "pdf" && !navigator.pdfViewerEnabled) {
      notice("当前浏览器不支持 PDF 预览。")
      return
    }
    setPreview(null)
    const controller = new AbortController()
    let url: string | undefined
    let worker: Worker | undefined
    const load = async (path: string): Promise<void> => {
      const response = await request(path, { signal: controller.signal })
      if (!response.ok) throw new Error()
      const blob = await response.blob()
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
        const text = await readTextPreview(blob)
        if (!controller.signal.aborted) setPreview(text)
      } else if ("mime" in format) {
        if (format.kind === "pdf" && await blob.slice(0, 5).text() !== "%PDF-") {
          if (!controller.signal.aborted) notice(failed)
          return
        }
        if (controller.signal.aborted) return
        url = URL.createObjectURL(blob.slice(0, blob.size, format.mime))
        setPreview({ kind: format.kind, url })
      }
    }
    void load(endpoint).catch(() => { if (!controller.signal.aborted) notice(failed) })
    return () => { controller.abort(); worker?.terminate(); if (url) URL.revokeObjectURL(url) }
  }, [endpoint, name, request])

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
    case "image": return <img alt={name} src={preview.url} onError={mediaError} />
    case "video": return <video aria-label={name} src={preview.url} controls playsInline onError={mediaError} />
    case "audio": return <audio aria-label={name} src={preview.url} controls onError={mediaError} />
  }
}

export function FilePreview({ file, endpoint, children }: {
  file: UploadRef; endpoint?: string; children: ReactNode
}) {
  const [open, setOpen] = useState(false)
  return <Dialog.Root open={open} onOpenChange={setOpen}>
    <Dialog.Trigger className="file-preview-trigger" aria-label={"预览 " + file.name}>{children}</Dialog.Trigger>
    <Dialog.Portal>
      <Dialog.Backdrop className="modal-backdrop" />
      <Dialog.Popup className="file-preview-dialog" aria-describedby={undefined}>
        <header>
          <div><Dialog.Title>{file.name}</Dialog.Title><small>{fileSize(file.size)}</small></div>
          <Dialog.Close className="rail-icon" aria-label="关闭文件预览"><X size={18} /></Dialog.Close>
        </header>
        <div className="file-preview-body">{open && <PreviewContent name={file.name} endpoint={endpoint} />}</div>
      </Dialog.Popup>
    </Dialog.Portal>
  </Dialog.Root>
}
