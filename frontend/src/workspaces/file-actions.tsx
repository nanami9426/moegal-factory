import { useEffect, useRef, useState, type FormEvent } from "react"
import { Dialog } from "@base-ui/react/dialog"
import { ArrowUp, Copy, Ellipsis, Folder, FolderInput, Pencil, Trash2 } from "lucide-react"

import { useAccount } from "@/auth/session"
import type { MenuAction } from "@/components/ui/context-menu"
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu"
import {
  fileError, joinPath, listDirectory, parentPath, protectedPath,
  type FileEntry, type Mutation, type WorkspaceUrl,
} from "./workspace-files"

export interface FileOperation {
  action: Mutation | "mkdir"
  path: string
  directory?: boolean
  version?: string
  uploadId?: string
}

const labels = { mkdir: "新建文件夹", rename: "重命名", move: "移动", copy: "复制", delete: "删除" }
const actions = [
  ["rename", Pencil], ["move", FolderInput], ["copy", Copy], ["delete", Trash2],
] as const

/** 右键和「更多操作」共用同一组权限、版本与确认入口。 */
export function fileMutations(entry: FileEntry, choose: (operation: FileOperation) => void): MenuAction[] {
  if (entry.role !== "regular") return []
  return actions.filter(([action]) => entry.permissions[action]).map(([action, icon], index) => ({
    label: labels[action], icon, danger: action === "delete", separatorBefore: index === 0 || action === "delete",
    run: () => choose({
      action, path: entry.path, directory: entry.kind === "directory", version: entry.version,
    }),
  }))
}

export function FileActions({ name, items }: { name: string; items: readonly MenuAction[] }) {
  if (!items.length) return null
  return <DropdownMenu>
    <DropdownMenuTrigger className="rail-icon" aria-label="更多操作" aria-description={name}
      title={"更多操作 · " + name}><Ellipsis /></DropdownMenuTrigger>
    <DropdownMenuContent className="file-menu" align="end">
      {items.map(({ label, icon: Icon, danger, run }) => <DropdownMenuItem key={label}
        variant={danger ? "destructive" : "default"} onClick={run}>
        {Icon && <Icon />}{label}
      </DropdownMenuItem>)}
    </DropdownMenuContent>
  </DropdownMenu>
}

function FolderPicker({ url, source, onChoose }: {
  url: WorkspaceUrl
  source: string
  onChoose: (folder: string) => void
}) {
  const { request } = useAccount()
  const [folder, setFolder] = useState("")
  const [folders, setFolders] = useState<FileEntry[] | null>(null)
  const [error, setError] = useState("")
  useEffect(() => {
    const controller = new AbortController()
    setFolders(null)
    setError("")
    void listDirectory(request, url, folder, controller.signal).then(entries => {
      if (controller.signal.aborted) return
      setFolders(entries.filter(entry => entry.kind === "directory" && entry.role === "regular"
        && entry.path !== source && entry.permissions.create && entry.permissions.read))
    }).catch(reason => {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : "暂时无法读取目录。")
    })
    return () => controller.abort()
  }, [folder, request, source, url])

  return <section className="folder-picker" aria-label="选择目录">
    <div>
      {folder && <button type="button" aria-label="返回上级" onClick={() => setFolder(parentPath(folder))}>
        <ArrowUp size={16} /></button>}
      <span>{folder || "根目录"}</span>
      <button type="button" disabled={!folders} onClick={() => onChoose(folder)}>选定此目录</button>
    </div>
    {error ? <p role="alert">{error}</p> : !folders ? <p role="status">正在读取…</p>
      : !folders.length ? <p>无可选子目录</p> : folders.map(item =>
        <button type="button" key={item.name} onClick={() => setFolder(item.path)}>
          <Folder size={16} />{item.name}</button>)}
  </section>
}

function initialValue({ action, path, directory, uploadId }: FileOperation): string {
  if (action === "mkdir") return ""
  const name = path.split("/").at(-1)!
  if (action === "rename" || uploadId) return name
  if (action !== "copy") return path
  const split = !directory && name.lastIndexOf(".") > 0 ? name.lastIndexOf(".") : name.length
  return joinPath(parentPath(path), name.slice(0, split) + " 副本" + name.slice(split))
}

function validate(operation: FileOperation, target: string, value: string): string {
  if (operation.action === "delete") return ""
  if ((operation.action === "mkdir" || operation.action === "rename") && value.includes("/")) {
    return "请输入名称，不要包含目录。"
  }
  if (target.includes("\\") || target.split("/").some(part => !part.trim() || part === "." || part === "..")) {
    return "请输入工作区内的相对路径，目录之间使用 /。"
  }
  if (protectedPath(target)) return "请选择普通工作目录，不能写入上传原件或项目记忆。"
  if (operation.path === target) return "请选择其他位置或更换名称。"
  if (operation.directory && target.startsWith(operation.path + "/")) return "不能将目录放入自身。"
  return ""
}

/**
 * 让用户明确目标，并使用打开菜单时的版本提交。发生冲突时保留输入，不自动覆盖。
 *
 * Args:
 *   operation: 原路径、动作和来源版本。创建目录时原路径指当前目录。
 *   url: 已绑定工作区和执行环境的接口地址生成器。
 *   onClose: 取消时关闭对话框，成功后带回操作提示并刷新列表。
 */
export function FileActionDialog({ operation, url, onClose }: {
  operation: FileOperation
  url: WorkspaceUrl
  onClose: (message?: string) => void
}) {
  const { request } = useAccount()
  const { action, path, directory, version, uploadId } = operation
  const [value, setValue] = useState(() => initialValue(operation))
  const [browsing, setBrowsing] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const cancel = useRef<HTMLButtonElement>(null)
  const input = useRef<HTMLInputElement>(null)
  const removing = action === "delete"
  const relocates = action === "move" || action === "copy"
  const label = labels[action]
  const target = action === "mkdir" ? joinPath(path, value) : action === "rename" ? joinPath(parentPath(path), value) : value

  async function submit(event: FormEvent): Promise<void> {
    event.preventDefault()
    if (busy || browsing) return
    const issue = validate(operation, target, value)
    if (issue) { setError(issue); return }
    setBusy(true)
    setError("")
    try {
      const response = await request(url("file-operations"), {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          action, path: action === "mkdir" ? target : path,
          destination: removing || action === "mkdir" ? undefined : target,
          expected_version: version, upload_id: uploadId,
          recursive: removing && directory ? true : undefined,
        }),
      })
      if (!response.ok) { setError(await fileError(response, label + "失败，请重试。")); return }
      onClose(removing ? "已删除 " + path : "已" + label + " · " + target)
    } catch { setError("连接中断，请刷新目录后确认结果。") }
    finally { setBusy(false) }
  }

  return <Dialog.Root open onOpenChange={open => { if (!open && !busy) onClose() }}>
    <Dialog.Portal>
      <Dialog.Backdrop className="modal-backdrop" />
      <Dialog.Popup className="modal-card file-dialog" initialFocus={removing ? cancel : input}>
        <form onSubmit={submit}>
          <Dialog.Title>{removing ? (directory ? "删除文件夹？" : "删除文件？") : label}</Dialog.Title>
          <Dialog.Description>
            {removing ? "将永久删除「" + path + "」" + (directory ? "及其所有内容" : "") + "，无法恢复。"
              : action === "mkdir" ? "所在目录 · " + (path || "根目录") : path}
          </Dialog.Description>
          {!removing && <label className="project-name">
            {relocates ? "目标路径" : action === "mkdir" ? "文件夹名称" : "新名称"}
            <input ref={input} value={value} required disabled={busy} autoComplete="off"
              onChange={event => { setValue(event.target.value); setError("") }} />
          </label>}
          {relocates && <div className="file-destination">
            <button type="button" aria-expanded={browsing} disabled={busy}
              onClick={() => setBrowsing(!browsing)}>{browsing ? "收起目录" : "选择目录"}</button>
            <p>从工作区根目录填写，包含名称。目标目录需已存在，同名文件不会被覆盖。</p>
            {browsing && <FolderPicker url={url} source={path} onChoose={folder => {
              setValue(joinPath(folder, value.split("/").at(-1) || path.split("/").at(-1)!))
              setBrowsing(false)
              setError("")
            }} />}
          </div>}
          {error && <p role="alert">{error}</p>}
          <div className="modal-actions">
            <button ref={cancel} type="button" disabled={busy} onClick={() => onClose()}>取消</button>
            <button className={removing ? "confirm-delete" : "confirm-create"} disabled={busy || browsing}>
              {busy ? "正在处理…" : removing ? "确认删除" : action === "mkdir" ? "创建" : "确认" + label}
            </button>
          </div>
        </form>
      </Dialog.Popup>
    </Dialog.Portal>
  </Dialog.Root>
}
