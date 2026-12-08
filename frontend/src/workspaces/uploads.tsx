import { useEffect, useRef, useState, type DragEvent } from "react"
import "./uploads.css"
import { Download, Paperclip, RotateCcw, Trash2, X } from "lucide-react"
import { useAccount } from "@/auth/session"
import type { UploadRef } from "@/chat/session"

export function fileSize(bytes: number) {
  if (bytes < 1024) return bytes + " B"
  return bytes < 1024 ** 2 ? Math.ceil(bytes / 1024) + " KiB" : (bytes / 1024 ** 2).toFixed(1) + " MiB"
}

interface Transfer { key: string; file: File; progress: number; error?: string }

export function useTransfers(endpoint: string, received: (ref: UploadRef) => void) {
  const { user } = useAccount()
  const [transfers, setTransfers] = useState<Transfer[]>([])
  const requests = useRef(new Map<string, XMLHttpRequest>())
  const picker = useRef<HTMLInputElement>(null)
  useEffect(() => {
    const pending = requests.current
    return () => { for (const req of pending.values()) req.abort(); pending.clear() }
  }, [])
  function remove(key: string) {
    requests.current.get(key)?.abort()
    requests.current.delete(key)
    setTransfers(items => items.filter(item => item.key !== key))
  }
  function start(file: File, key = crypto.randomUUID() as string) {
    const entry = { key, file, progress: 0 }
    setTransfers(items => [...items.filter(item => item.key !== key), entry])
    const update = (change: Partial<Transfer>) => setTransfers(items => items.map(t => t.key === key ? { ...t, ...change } : t))
    if (file.size > 32 * 1024 ** 2) { update({ error: "单文件上限为 32 MiB。" }); return }
    const req = new XMLHttpRequest()
    requests.current.set(key, req)
    req.open("POST", endpoint + "?" + new URLSearchParams({ name: file.name, size: String(file.size) }))
    req.setRequestHeader("X-Moegal-User", user.id)
    req.setRequestHeader("Idempotency-Key", key)
    req.responseType = "json"
    req.upload.onprogress = e => { if (e.lengthComputable) update({ progress: Math.round(e.loaded * 100 / e.total) }) }
    req.onerror = () => { requests.current.delete(key); update({ error: "上传中断。" }) }
    req.onload = () => {
      requests.current.delete(key)
      if (req.status >= 200 && req.status < 300 && typeof req.response?.id === "string") {
        received(req.response)
        remove(key)
      } else update({ error: typeof req.response?.detail === "string" ? req.response.detail : "上传失败。" })
    }
    req.send(file)
  }
  const drop = (event: DragEvent) => {
    if (!event.dataTransfer.types.includes("Files")) return
    event.preventDefault()
    for (const file of Array.from(event.dataTransfer.files)) start(file)
  }
  return {
    busy: transfers.length > 0, drop,
    drag: (event: DragEvent) => { if (event.dataTransfer.types.includes("Files")) event.preventDefault() },
    button: <><input hidden ref={picker} type="file" multiple aria-label="选择上传文件" onChange={e => {
      for (const file of Array.from(e.target.files ?? [])) start(file)
      e.target.value = ""
    }} /><button className="rail-icon upload-trigger" type="button" title="上传文件" aria-label="上传文件"
      onClick={() => picker.current?.click()}><Paperclip size={17} /></button></>,
    status: transfers.length > 0 && <div className="upload-chips" aria-live="polite">{transfers.map(t =>
      <span className="upload-chip" key={t.key}><span>{t.file.name} · {fileSize(t.file.size)} · {t.error ?? t.progress + "%"}</span>
        {t.error && <button type="button" title="重试上传" onClick={() => start(t.file, t.key)}><RotateCcw size={14} /></button>}
        <button type="button" aria-label={"移除 " + t.file.name} onClick={() => remove(t.key)}><X size={14} /></button></span>)}</div>,
  }
}

export function UploadManager({ base, revision }: { base: string; revision: string }) {
  const { request } = useAccount()
  const [items, setItems] = useState<UploadRef[]>([])
  const [error, setError] = useState("")
  const [reload, setReload] = useState(0)
  const [deleting, setDeleting] = useState<string | null>(null)
  const transfers = useTransfers(base, () => setReload(n => n + 1))
  useEffect(() => {
    const abort = new AbortController()
    request(base, { signal: abort.signal }).then(async response => {
      if (!response.ok) throw new Error()
      const list = await response.json()
      if (!abort.signal.aborted) { setItems(list); setError("") }
    }).catch(() => { if (!abort.signal.aborted) setError("暂时无法读取上传文件。") })
    return () => abort.abort()
  }, [request, base, revision, reload])
  async function remove(item: UploadRef) {
    try {
      const response = await request(base + "/" + item.id, { method: "DELETE" })
      if (!response.ok) throw new Error()
      setDeleting(null)
      setReload(n => n + 1)
      window.dispatchEvent(new Event("moegal-upload-deleted"))
    } catch { setError("删除失败，请重试。") }
  }
  return <section className="upload-manager" onDragOver={transfers.drag} onDrop={transfers.drop}>
    <div className="upload-heading"><strong>user_upload/</strong>{transfers.button}
      <button className="rail-icon" type="button" aria-label="刷新上传文件" onClick={() => setReload(n => n + 1)}><RotateCcw size={16} /></button></div>
    {transfers.status}
    {error && <p role="alert">{error}</p>}
    {items.length === 0 && !error && <p>暂无上传文件</p>}
    <ul>{items.map(item => <li key={item.id}><span>{item.name}<small>{fileSize(item.size)}</small></span>
      <a href={base + "/" + item.id} download={item.name} aria-label={"下载 " + item.name}><Download size={16} /></a>
      {deleting === item.id ? <><button type="button" onClick={() => void remove(item)}>确认删除</button>
        <button type="button" onClick={() => setDeleting(null)}>取消</button></> :
        <button type="button" aria-label={"删除 " + item.name} onClick={() => setDeleting(item.id)}><Trash2 size={16} /></button>}</li>)}</ul>
  </section>
}
