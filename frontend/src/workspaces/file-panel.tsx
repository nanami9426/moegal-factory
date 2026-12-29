import { createContext, useEffect, useMemo, useRef, useState, type ComponentProps } from "react"
import { Dialog } from "@base-ui/react/dialog"
import { isTauri } from "@tauri-apps/api/core"
import {
  ArrowUp, BookMarked, ChevronRight, Download, Eye, FilePlus2, FileText, Folder, FolderOpen, FolderPlus, FolderUp, Image,
  Paperclip, RefreshCw, X,
} from "lucide-react"
import { executionNames, useAccount, type ExecutionEnvironment } from "../auth/session"
import { copyAction, DesktopMenu, downloadAction, type MenuAction } from "@/components/ui/context-menu"
import { directoryActions, workspaceActions } from "@/desktop/native-files"

import { FileActionDialog, FileActions, fileMutations, type FileOperation } from "./file-actions"
import { FilePreview } from "./file-preview"
import { fileSize, previewFormat, usesImagePreview } from "./preview-formats"
import { UploadManager, useTransfers } from "./uploads"
import {
  fileError, fileInfo, listDirectory, parentPath, previewUrl, workspaceUrl, type FileEntry, type WorkspaceUrl,
} from "./workspace-files"

type Contents = { entries: FileEntry[] } | { content: string } | { error: string }
const uploadPath = "user_upload"

function SpecialFolder({ kind, name, base, onClick, ...button }: {
  kind: "upload" | "memory"
  base: string
  name: string
  onClick: () => void
} & Pick<ComponentProps<"button">, "disabled" | "onDrop" | "onDragOver" | "onDragLeave">) {
  const memory = kind === "memory"
  const Icon = memory ? BookMarked : FolderUp
  const account = useAccount()
  return <DesktopMenu label="文件夹操作" items={[
    { label: "打开", icon: FolderOpen, run: onClick, disabled: button.disabled },
    ...(button.disabled ? [] : directoryActions(account, base, name, undefined, "复制绝对路径")),
    copyAction("复制相对路径", name),
  ]}>
    <button type="button" className="special-folder" onClick={onClick}
      aria-description={memory ? "只读，可预览和下载" : undefined} {...button}>
      <Icon size={18} />
      <span>{name} <small>{memory ? "项目记忆" : "上传原件"}</small></span>
      <ChevronRight size={15} />
    </button>
  </DesktopMenu>
}

export type FileTarget = { path: string; version: string; environment: ExecutionEnvironment }
interface PanelLocation {
  base: string
  environment?: ExecutionEnvironment
  revision: string
  handle: Dialog.Handle<FileTarget>
}
export const FilePanelContext = createContext<PanelLocation | null>(null)

export function FilePanel({ base, project, name, environment, revision, handle, onClose }: PanelLocation & {
  project: boolean
  name: string
  onClose: () => void
}) {
  const title = project ? "项目文件" : "本对话文件"
  const [open, setOpen] = useState(false)
  return <Dialog.Root handle={handle} open={open} onOpenChange={next => {
    setOpen(next)
    if (!next) onClose()
  }}>{({ payload }) => <>
    <Dialog.Trigger className="rail-icon file-trigger" aria-label={"查看" + title} title={"查看" + title}><FolderOpen size={19} /></Dialog.Trigger>
    <Dialog.Portal><Dialog.Backdrop className="history-backdrop" />
      <Dialog.Popup className="project-files" aria-describedby={undefined}>
        <header><div><Dialog.Title>{title}</Dialog.Title><span>{name}</span>
          {environment && <span> · {executionNames[environment]}</span>}</div>
          <Dialog.Close className="rail-icon" aria-label={"关闭" + title}><X size={18} /></Dialog.Close>
        </header>
        {open && (environment && (!payload || payload.environment === environment)
          ? <Browser key={base + "/" + environment} base={base} project={project} target={payload}
              environment={environment} revision={revision} />
          : <div className="file-body"><p role="status">
              {payload && environment ? "工作区位置已改变，请切回原环境。" : "尚未确认工作区位置。"}
            </p></div>)}
      </Dialog.Popup>
    </Dialog.Portal>
  </>}</Dialog.Root>
}

function Browser({ base, project, environment, revision, target }: {
  base: string
  project: boolean
  environment: ExecutionEnvironment
  revision: string
  target?: FileTarget
}) {
  const account = useAccount()
  const { request } = account
  const url = useMemo(() => workspaceUrl(base, project ? undefined : environment), [base, environment, project])
  // 从任务定位时只知道路径。按需读取当前目录权限，返回上级时再读取父目录。
  const [stack, setStack] = useState<(FileEntry | string)[]>(() => {
    const parts = target?.path.split("/").slice(0, -1) ?? []
    return parts.map((_, index) => parts.slice(0, index + 1).join("/"))
  })
  const last = stack.at(-1)
  const current = typeof last === "string" ? undefined : last
  const path = typeof last === "string" ? last : last?.path ?? ""
  const inUploads = path === uploadPath
  const [reload, setReload] = useState(0)
  const [data, setData] = useState<Contents | null>(null)
  const [operation, setOperation] = useState<FileOperation | null>(null)
  const [message, setMessage] = useState("")
  const refresh = () => setReload(value => value + 1)
  const transfers = useTransfers(base + "/files", { directory: path, environment, received: refresh })
  // 上传请求由面板持有，返回上级或打开其他目录时仍继续传输。
  const originals = useTransfers(base + "/uploads", { environment, received: refresh, showLabel: true })
  const writable = !path || (current?.role === "regular" && current.permissions.create)
  useEffect(() => {
    // 原件只能按附件 ID 访问，进入该目录时由 UploadManager 读取独立的附件列表。
    if (inUploads) return
    const controller = new AbortController()
    const signal = controller.signal
    async function load(): Promise<void> {
      try {
        if (typeof last === "string") {
          const directory = await fileInfo(request, url, path, signal)
          if (directory.kind !== "directory") throw new Error("原目录已不存在。")
          if (!signal.aborted) setStack(previous => [...previous.slice(0, -1), directory])
        } else if (last?.kind === "file") {
          const response = await request(url("file", { path }), { signal, cache: "no-store" })
          if (!response.ok) throw new Error(await fileError(response, "暂时无法读取文件。"))
          const { content } = await response.json()
          if (!signal.aborted) setData({ content })
        } else {
          const entries = await listDirectory(request, url, path, signal)
          if (!signal.aborted) setData({ entries: project ? entries : entries.filter(item => item.role !== "memory") })
        }
      } catch (error) {
        if (!signal.aborted) setData({ error: error instanceof Error ? error.message : "暂时无法读取。" })
      }
    }
    void load()
    return () => controller.abort()
  }, [request, url, project, path, last, revision, reload, inUploads])

  function navigate(next: (FileEntry | string)[]): void {
    setData(null)
    setMessage("")
    setStack(next)
  }
  const locating = !!target && parentPath(target.path) === path && !!data && "entries" in data
  const match = locating ? data.entries.find(entry => entry.path === target.path) : undefined
  const memory = !path && data && "entries" in data
    ? data.entries.find(entry => entry.role === "memory" && entry.kind === "directory") : undefined
  const enterUploads = () => navigate([uploadPath])
  const createFolder = () => setOperation({ action: "mkdir", path })
  const canAdd = writable && data && "entries" in data
  const canDrop = canAdd && isTauri()
  const directories = directoryActions(account, base, current?.kind === "file" ? parentPath(path) : path)
  const explorer = directories[0]
  const menu: MenuAction[] = []
  if (canAdd) {
    menu.push(
      { label: "新建文件夹", icon: FolderPlus, run: createFolder },
      { label: "添加文件", icon: FilePlus2, run: transfers.pick },
    )
  } else if (inUploads) {
    menu.push({ label: "上传文件", icon: Paperclip, run: originals.pick })
  }
  if (current?.kind !== "file") {
    menu.push(...directories)
    menu.push({ label: "刷新文件列表", icon: RefreshCw, run: refresh, separatorBefore: menu.length > 0 })
  }
  return <>
    <div className="file-path">
      {path && <button className="rail-icon" aria-label="上一级目录"
        onClick={() => navigate(stack.slice(0, -1))}><ArrowUp size={16} /></button>}
      <span>{path || (project ? "项目根目录" : "对话根目录")}</span>
      {explorer && <button type="button" aria-label={explorer.label} title={explorer.label} onClick={explorer.run}>
        <FolderOpen size={16} />
      </button>}
      {current?.permissions.download && <DownloadLink entry={current} url={url} />}
      <button className="rail-icon" aria-label="刷新文件" title="刷新文件" onClick={refresh}><RefreshCw size={16} /></button>
    </div>
    {inUploads && <div className="file-toolbar">{originals.button}</div>}
    {canAdd && <div className="file-toolbar">
      <button type="button" onClick={createFolder}>
        <FolderPlus size={16} />新建文件夹
      </button>
      {transfers.button}
    </div>}
    {transfers.dropNotice}
    {originals.dropNotice}
    {transfers.status}
    {originals.status}
    {locating && match?.version !== target.version && <p role="status" className="file-message">
      {match ? "同名文件已更改，目录中显示的是当前版本。" : "原路径不存在，文件可能已移动或删除。"}
    </p>}
    {message && <p role="status" className="file-message">{message}
      <button aria-label="关闭提示" onClick={() => setMessage("")}><X size={14} /></button></p>}
    {inUploads ? <UploadManager base={base + "/uploads"} onDragOver={originals.drag} onDragLeave={originals.leave}
      onDrop={originals.drop} menu={menu}
      onCopy={file => setOperation({ action: "copy", uploadId: file.id, path: "user_upload/" + file.name })}
      environment={environment} revision={revision + "/" + reload} />
    : <DesktopMenu label="目录操作" items={menu}><div
      className={transfers.dragging ? "file-body file-drop-active" : "file-body"}
      onDragOver={canDrop ? transfers.drag : undefined} onDragLeave={transfers.leave}
      onDrop={canDrop ? transfers.drop : undefined}>
      {!path && <>
        <SpecialFolder base={base} kind="upload" name={uploadPath} onClick={enterUploads}
          onDragOver={event => { transfers.endDrag(); originals.drag(event) }} onDragLeave={originals.leave}
          onDrop={event => {
            transfers.endDrag()
            if (originals.drop(event)) enterUploads()
          }} />
        {memory && <SpecialFolder base={base} kind="memory" name={memory.name} disabled={!memory.permissions.read}
          onDragOver={event => {
            if (!canDrop || !event.dataTransfer.types.includes("Files")) return
            transfers.endDrag()
            event.preventDefault()
            event.stopPropagation()
            event.dataTransfer.dropEffect = "none"
          }}
          onDrop={event => {
            if (!canDrop || !event.dataTransfer.types.includes("Files")) return
            event.preventDefault()
            event.stopPropagation()
            setMessage("项目记忆只读，请拖到普通工作目录。")
          }}
          onClick={() => navigate([memory])} />}
      </>}
      {!data ? <p role="status">正在读取…</p> : "error" in data ? <p role="alert">{data.error}</p>
        : "content" in data ? <pre aria-label="文件正文">{data.content}</pre>
        : data.entries.length ? <ul>{data.entries.map(entry => entry === memory ? null :
          <FileRow key={entry.path} base={base} entry={entry} url={url} located={entry === match} open={() => navigate([...stack, entry])}
            choose={setOperation} />)}</ul> : <p>{path ? "目录为空" : "暂无其他文件"}</p>}
    </div></DesktopMenu>}
    {operation && <FileActionDialog operation={operation} url={url} onClose={result => {
      setOperation(null)
      if (result) { setMessage(result); refresh() }
    }} />}
  </>
}

function useDownloadHref(entry: FileEntry, url: WorkspaceUrl): string {
  const { api } = useAccount()
  return api.link(url("download", { path: entry.path }))
}

export function DownloadLink({ entry, url }: { entry: FileEntry; url: WorkspaceUrl }) {
  const href = useDownloadHref(entry, url)
  return <a className="rail-icon" aria-label={"下载 " + entry.name} title="下载"
    download={entry.name} href={href}><Download /></a>
}

const dateFormat = new Intl.DateTimeFormat("zh-CN", {
  year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false,
})

function details(entry: FileEntry): string {
  const extension = entry.name.includes(".") ? entry.name.split(".").pop()?.toUpperCase() : ""
  const type = entry.kind === "directory" ? "文件夹" : extension || entry.media_type || "文件"
  const time = entry.modified_at ? Date.parse(entry.modified_at) : NaN
  const p = entry.permissions
  const access = entry.role === "memory" ? "记忆 · 只读"
    : !p.read ? "不可预览" : p.rename || p.move || p.delete || p.create ? "" : "只读"
  return [type, access, entry.size != null && fileSize(entry.size), Number.isFinite(time) && dateFormat.format(time)]
    .filter(Boolean).join(" · ")
}

function scrollIntoView(row: HTMLLIElement | null): void {
  row?.scrollIntoView({ block: "nearest" })
}

function FileRow({ base, entry, url, open, choose, located }: {
  base: string
  entry: FileEntry
  url: WorkspaceUrl
  located: boolean
  open: () => void
  choose: (operation: FileOperation) => void
}) {
  const account = useAccount()
  const format = previewFormat(entry.name)
  const directory = entry.kind === "directory"
  // 小文本保留原来的目录内阅读，较长文本通过下载接口分段预览。
  const image = usesImagePreview(entry)
  const inline = directory || (!image && (entry.size ?? 0) <= 256 * 1024 &&
    (format.kind === "text" || (format.kind === "unsupported" && (!entry.name.includes(".") || entry.media_type?.startsWith("text/")))))
  const Icon = directory ? Folder : image || format.kind === "image" ? Image : FileText
  const meta = details(entry)
  const title = <>
    <Icon size={17} />
    <span>{entry.name}<small title={entry.media_type ?? undefined}>{meta}</small></span>
  </>
  const preview = useRef<HTMLButtonElement>(null)
  const href = useDownloadHref(entry, url)
  const mutations = fileMutations(entry, choose)
  const native = workspaceActions(account, base, entry)
  const menu: MenuAction[] = []
  if (entry.permissions.read) {
    menu.push({
      label: directory ? "打开" : "预览", icon: directory ? FolderOpen : Eye,
      run: inline ? open : () => preview.current?.click(),
    })
  }
  if (entry.permissions.download) menu.push(downloadAction(href, entry.name))
  menu.push(...native)
  if (window.__MOEGAL_NATIVE_FILES__) menu.push(copyAction(directory ? "复制文件夹名称" : "复制文件名", entry.name))
  menu.push(copyAction("复制相对路径", entry.path), ...mutations)

  return <DesktopMenu label={directory ? "文件夹操作" : "文件操作"} items={menu}>
    <li className="file-row" data-located={located || undefined} ref={located ? scrollIntoView : undefined}>
      {inline || !entry.permissions.read
        ? <button className="file-name" aria-label={entry.name} aria-description={meta}
            disabled={!entry.permissions.read} onClick={open}>{title}</button>
        : <FilePreview file={entry} label={entry.name} endpoint={previewUrl(url, entry)} original={false}
            triggerRef={preview} imageMenu={native}>{title}</FilePreview>}
      {entry.permissions.download && <DownloadLink entry={entry} url={url} />}
      <FileActions name={entry.name} items={mutations} />
    </li>
  </DesktopMenu>
}
