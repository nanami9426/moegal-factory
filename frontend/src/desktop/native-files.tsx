import { useEffect, useState } from "react"
import { Channel, invoke, isTauri } from "@tauri-apps/api/core"
import { ClipboardCopy, ExternalLink, FolderOpen, Image, Save, X, type LucideIcon } from "lucide-react"

import type { AccountSession } from "@/auth/session"
import type { MenuAction } from "@/components/ui/context-menu"
import type { FileEntry } from "@/workspaces/workspace-files"
import type { UploadRef } from "@/chat/session"
import { fileSize } from "@/workspaces/preview-formats"
import "./native-files.css"

declare global {
  interface Window { __MOEGAL_NATIVE_FILES__?: boolean }
}

type Owner = Pick<AccountSession, "source" | "user">
type Action = "open" | "reveal" | "copy_path" | "copy_image" | "save" | "save_open"

interface Reference {
  collection: "workspaces" | "sessions"
  id: string
  kind: "directory" | "file" | "upload"
  path?: string
  version?: string
  upload_id?: string
}

interface Target {
  source: "local" | "cloud"
  owner: string
  file: Reference
}

type Progress = { written: number; total: number }
type Notice = { message: string; saved?: string; error?: boolean; progress?: Progress; id?: string }
const eventName = "moegal:native-files"

function notify(notice: Notice): void {
  window.dispatchEvent(new CustomEvent(eventName, { detail: notice }))
}

function failed(error: unknown, id?: string): void {
  notify({ id, error: error !== "已取消保存。", message: typeof error === "string" ? error : "桌面操作失败，请重试。" })
}

/** 仅传输引用和进度。宿主从 WebView2 取得当前登录状态，在打开保存框后再次核验账号。 */
async function run(action: Action, target: Target, name: string): Promise<void> {
  const id = crypto.randomUUID()
  let finished = false
  try {
    const progress = new Channel<Progress>()
    progress.onmessage = data => {
      if (!finished) notify({ message: name, progress: data, id })
    }
    const result = await invoke<{message: string; saved?: string}>("native_file", { action, target, id, progress })
    notify({ ...result, id })
  } catch (error) {
    failed(error, id)
  } finally {
    finished = true
  }
}

function command(target: Target, name: string, action: Action, label: string, icon: LucideIcon): MenuAction {
  return { label, icon, run: () => { void run(action, target, name) } }
}

/** 使用菜单项所属账号，而不是当前打开聊天的默认位置。路径和 URL 均不能由页面指定为本机绝对地址。 */
function identify(account: Owner, base: string, file: Omit<Reference, "collection" | "id">): Target | null {
  if (!isTauri() || !window.__MOEGAL_NATIVE_FILES__ || account.source === "legacy") return null
  const match = /^\/(workspaces|sessions)\/([^/]+)(?:\/uploads)?$/.exec(base)
  if (!match) return null
  return {
    source: account.source, owner: account.user.id,
    file: { collection: match[1] === "sessions" ? "sessions" : "workspaces", id: match[2], ...file },
  }
}

export function directoryActions(
  owner: Owner, base: string, path = "", version?: string, copyLabel = "复制当前目录路径",
): MenuAction[] {
  const target = identify(owner, base, { kind: "directory", path, version })
  if (target?.source !== "local") return []
  return [
    command(target, path, "open", "在资源管理器中打开", FolderOpen),
    command(target, path, "copy_path", copyLabel, ClipboardCopy),
  ]
}

// 这里只决定显示哪些选项。宿主独立检查来源、文件类型和允许的后缀，并对工程或文档二次确认。
const openable = /\.(?:png|jpe?g|webp|gif|bmp|avif|tiff?|wav|mp3|flac|ogg|aac|m4a|mp4|mov|webm|mkv|avi|txt|md|json|log|blend|fbx|obj|glb|gltf|psd|psb|kra|aseprite|pdf|docx|xlsx|pptx|odt|ods|odp|csv)$/i

function fileActions(target: Target | null, name: string, readOnly: boolean, size: number | null): MenuAction[] {
  if (!target) return []
  const local = target.source === "local"
  const items: MenuAction[] = []
  if (local) {
    if (!readOnly && openable.test(name)) {
      items.push(command(target, name, "open", "使用默认程序打开", ExternalLink))
    }
    items.push(command(target, name, "reveal", "在资源管理器中显示", FolderOpen))
    items.push(command(target, name, "copy_path", "复制绝对路径", ClipboardCopy))
  }
  items.push({ ...command(target, name, "save", "另存为…", Save), separatorBefore: local })
  if (!local && openable.test(name)) {
    items.push(command(target, name, "save_open", "保存到本机并打开…", ExternalLink))
  }
  if (/\.(png|jpe?g|gif|webp)$/i.test(name) && (size == null || size <= 32 * 1024 * 1024)) {
    items.push(command(target, name, "copy_image", "复制图片", Image))
  }
  return items
}

export function workspaceActions(owner: Owner, base: string, entry: FileEntry): MenuAction[] {
  if (entry.kind === "directory") {
    return entry.permissions.read ? directoryActions(owner, base, entry.path, entry.version, "复制绝对路径") : []
  }
  if (!entry.version || !entry.permissions.download || entry.role === "upload") return []
  return fileActions(identify(owner, base, { kind: "file", path: entry.path, version: entry.version }),
    entry.name, entry.role !== "regular", entry.size)
}

export function attachmentActions(owner: Owner, base: string, file: UploadRef): MenuAction[] {
  if (file.deleted) return []
  return fileActions(identify(owner, base, { kind: "upload", upload_id: file.id }), file.name, true, file.size)
}

export function NativeFileStatus() {
  const [notice, setNotice] = useState<Notice | null>(null)
  const [saving, setSaving] = useState<Notice | null>(null)
  useEffect(() => {
    let timer = 0
    function change(event: Event) {
      const value = (event as CustomEvent<Notice>).detail
      // 完成复制、定位或第二次另存被拒绝，都不应把正在进行的取消入口清掉。
      if (value.progress) { setSaving(value); return }
      setSaving(current => current?.id === value.id ? null : current)
      window.clearTimeout(timer)
      setNotice(value.message ? value : null)
      if (!value.progress) timer = window.setTimeout(() => setNotice(null), value.saved || value.error ? 7000 : 2200)
    }
    window.addEventListener(eventName, change)
    return () => {
      window.removeEventListener(eventName, change)
      window.clearTimeout(timer)
    }
  }, [])
  if (!saving && !notice) return null
  const { message, error, progress, saved, id } = (saving ?? notice)!
  return <section role={error ? "alert" : "status"} className="native-file-notice">
    <div>
      <strong>{message}</strong>
      {progress && <>
        <progress value={progress.written} max={progress.total || 1} aria-label="保存进度" />
        <small>{fileSize(progress.written)} / {fileSize(progress.total)}</small>
        {notice && <small>{notice.message}</small>}
      </>}
    </div>
    {progress && <button type="button" onClick={() => void invoke("cancel_native_save", { id }).catch(failed)}>取消保存</button>}
    {saved && <button type="button" onClick={() => void invoke("reveal_saved", { id: saved }).catch(failed)}>打开所在目录</button>}
    {!progress && <button type="button" aria-label="关闭文件操作提示" onClick={() => setNotice(null)}><X size={16} /></button>}
  </section>
}
