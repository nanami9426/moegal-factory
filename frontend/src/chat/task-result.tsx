import { useContext, useEffect, useRef, useState } from "react"
import { Dialog } from "@base-ui/react/dialog"
import { ChevronRight, Eye, FolderOpen } from "lucide-react"
import { DesktopMenu, copyAction, downloadAction, type MenuAction } from "@/components/ui/context-menu"
import { workspaceActions } from "@/desktop/native-files"

import { executionNames, useAccount, type ExecutionEnvironment } from "@/auth/session"
import { DownloadLink, FilePanelContext } from "@/workspaces/file-panel"
import { FilePreview } from "@/workspaces/file-preview"
import { fileSize, previewFormat, usesImagePreview } from "@/workspaces/preview-formats"
import {
  fileInfo, previewUrl, protectedPath, workspaceUrl, type FileEntry, type WorkspaceUrl,
} from "@/workspaces/workspace-files"
import type { BackgroundTask } from "./session"

type Output = { path: string; size: number; version: string }
const outputPageSize = 8

function isOutput(value: unknown): value is Output {
  if (!value || typeof value !== "object") return false
  const { path, size, version } = value as Partial<Output>
  return typeof path === "string" && !protectedPath(path) && !/[\\:]/.test(path)
    && path.split("/").every(part => part && part !== "." && part !== "..")
    && typeof size === "number" && Number.isSafeInteger(size) && size >= 0
    && typeof version === "string" && !!version
}

/**
 * 核对历史任务的结果引用。只请求元数据，点预览和下载时再按原版本读取内容。
 *
 * Args:
 *   output: 任务完成时保存的路径、大小与版本。
 *   environment: 提交任务时绑定的工作区位置。
 */
function OutputFile({ output, environment }: { output: Output; environment: ExecutionEnvironment }) {
  const { path, version, size } = output
  const account = useAccount()
  const { request } = account
  const trigger = useRef<HTMLButtonElement>(null)
  const panel = useContext(FilePanelContext)
  const base = panel?.environment === environment ? panel.base : undefined
  const [current, setCurrent] = useState<FileEntry | string | null>(null)
  useEffect(() => {
    if (!base) return
    const controller = new AbortController()
    const { signal } = controller
    void fileInfo(request, workspaceUrl(base, environment), path, signal).then(entry => {
      if (signal.aborted) return
      const matches = entry.kind === "file" && entry.role === "regular" && entry.path === path
        && entry.version === version && entry.size === size
      setCurrent(matches ? entry : "文件已更改，请在文件面板查看当前版本。")
    }).catch(error => {
      if (!signal.aborted) setCurrent(error instanceof Error ? error.message : "暂时无法核对文件。")
    })
    return () => controller.abort()
  }, [request, base, environment, path, version, size, panel?.revision])

  const entry = base && current && typeof current !== "string" && current.version === version
    && current.path === path && current.size === size ? current : null
  const url: WorkspaceUrl | null = base
    ? (route, params) => workspaceUrl(base, environment)(route, { ...params, version })
    : null
  const preview = entry?.permissions.read && (usesImagePreview(entry) || previewFormat(entry.name).kind !== "unsupported")
  const name = <span>{path}<small>{fileSize(size)}</small></span>
  const items: MenuAction[] = []
  const native = entry && base ? workspaceActions(account, base, entry) : []
  if (entry && base && url) {
    if (preview) items.push({ label: "预览", icon: Eye, run: () => trigger.current?.click() })
    if (entry.permissions.download) {
      items.push(downloadAction(account.api.link(url("download", { path })), entry.name))
    }
    items.push(...native, copyAction("复制文件名", entry.name),
      copyAction("复制相对路径", path))
  }
  return <DesktopMenu label="任务产物操作" items={items}><li>
    {entry && preview && url ? <FilePreview file={entry} endpoint={previewUrl(url, entry)} original={false}
      triggerRef={trigger} imageMenu={native} label={"预览 " + path}>{name}</FilePreview> : name}
    {entry?.permissions.download && url && <DownloadLink entry={entry} url={url} />}
    {base && panel && <Dialog.Trigger className="rail-icon" title="在文件面板中定位"
      aria-label={"定位 " + path} handle={panel.handle} payload={{ path, version, environment }}>
      <FolderOpen aria-hidden="true" />
    </Dialog.Trigger>}
    {base && typeof current === "string" && <p role="status">{current}</p>}
  </li></DesktopMenu>
}

function OutputFiles({ files, environment, compact }: {
  files: Output[]
  environment: ExecutionEnvironment
  compact: boolean
}) {
  const [open, setOpen] = useState(!compact)
  // 列表每展开一页才核对这一批文件，避免加载历史聊天时为所有文件发起请求。
  const [limit, setLimit] = useState(outputPageSize)
  const panel = useContext(FilePanelContext)
  return <section className="task-files">
    {compact ? <button type="button" className="task-files-toggle" aria-expanded={open}
      onClick={() => setOpen(value => !value)}><ChevronRight />{files.length} 个输出文件</button> : <h4>输出文件</h4>}
    {open && <>
      {panel?.environment && panel.environment !== environment &&
        <p className="task-output-note">请切回{executionNames[environment]}查看这些文件。</p>}
      <ul aria-label="输出文件">{files.slice(0, limit).map(file =>
        <OutputFile key={file.path} output={file} environment={environment} />)}</ul>
      {files.length > limit && <button type="button" className="task-files-toggle"
        onClick={() => setLimit(value => value + outputPageSize)}>显示更多文件（剩余 {files.length - limit} 个）</button>}
    </>}
  </section>
}

/**
 * 将文件、复核和交付提示从结构化结果中分开展示，旧任务的自定义字段保留原样。
 *
 * Args:
 *   task: 来自当前聊天的任务快照。
 *   compact: 聊天里收起文件并隐藏剩余 JSON，详情里完整展示。
 */
export function TaskResult({ task, compact = false }: { task: BackgroundTask; compact?: boolean }) {
  if (!task.result) return null
  const { outputs, warnings, needs_review, message, error_type } = task.result
  if (compact && !outputs && !warnings && !needs_review && error_type !== "delivery") return null
  const data = { ...task.result }
  const files = task.execution_environment && task.state === "completed" && Array.isArray(outputs)
    && outputs.length && outputs.every(isOutput) ? outputs : null
  const notes = Array.isArray(warnings) && warnings.every(item => typeof item === "string") ? warnings : []
  const deliveryError = error_type === "delivery" && typeof message === "string" && task.state === "failed"
  if (files) delete data.outputs
  if (notes.length) delete data.warnings
  if (needs_review === true) delete data.needs_review
  if (deliveryError) { delete data.message; delete data.error_type }
  return <>
    {(needs_review === true || notes.length > 0 || deliveryError) && <section className="task-review">
      {needs_review === true && <strong>需要人工复核</strong>}
      {deliveryError && <p>{message}</p>}
      {notes.map((note, index) => <p key={index}>{note}</p>)}
    </section>}
    {files && task.execution_environment &&
      <OutputFiles files={files} environment={task.execution_environment} compact={compact} />}
    {!compact && (!Object.keys(task.result).length || Object.keys(data).length > 0) && <section>
      <h4>任务结果</h4>
      <pre className="task-log" aria-label="任务结果">{JSON.stringify(data, null, 2)}</pre>
    </section>}
  </>
}
