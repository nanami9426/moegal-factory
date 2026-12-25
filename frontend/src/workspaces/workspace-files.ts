import type { ExecutionEnvironment } from "@/auth/session"
import { usesImagePreview } from "./preview-formats"

export type Mutation = "rename" | "move" | "copy" | "delete"
type Permissions = Record<Mutation | "read" | "download" | "create", boolean>

export interface FileEntry {
  name: string
  path: string
  kind: "directory" | "file"
  role: "regular" | "memory" | "upload"
  size: number | null
  modified_at?: string
  media_type?: string | null
  version?: string
  permissions: Permissions
}

export type WorkspaceUrl = (route: string, params?: Record<string, string>) => string

export async function fileInfo(
  request: typeof fetch,
  url: WorkspaceUrl,
  path: string,
  signal: AbortSignal,
): Promise<FileEntry> {
  const response = await request(url("file-info", { path }), { signal, cache: "no-store" })
  if (response.status === 404) throw new Error("原路径不存在，文件可能已移动或删除。")
  if (!response.ok) throw new Error(await fileError(response, "暂时无法核对文件。"))
  return response.json()
}

export function workspaceUrl(base: string, environment?: ExecutionEnvironment): WorkspaceUrl {
  return (route, params) => {
    const query = new URLSearchParams(params)
    // 普通聊天需核对偏好，避免其他标签页切换环境后误操作。
    if (environment) query.set("execution_environment", environment)
    return base + "/" + route + (query.size ? "?" + query : "")
  }
}

export function previewUrl(url: WorkspaceUrl, entry: FileEntry): string {
  return usesImagePreview(entry)
    ? url("image", { path: entry.path })
    : url("download", { path: entry.path, preview: "true" })
}

export function joinPath(parent: string, name: string): string {
  return parent ? parent + "/" + name : name
}

export function parentPath(path: string): string {
  return path.split("/").slice(0, -1).join("/")
}

export function protectedPath(path: string): boolean {
  return /^(memory|user_upload)(\/|$)/i.test(path)
}

export async function fileError(response: Response, fallback: string): Promise<string> {
  const body = await response.json().catch(() => null)
  if (typeof body?.detail === "string") return body.detail
  if (response.status === 403) return "没有权限操作此文件。"
  if (response.status === 409) return "工作区已变化或正在使用，请刷新后重试。"
  return fallback
}

type Listing = Pick<FileEntry, "name" | "kind"> & Partial<FileEntry>

/**
 * 列出面板和目标选择器共用的目录。旧接口只有名称和类型，只允许浏览。
 *
 * Args:
 *   request: 已登录账号的请求方法。
 *   url: 当前工作区的接口地址生成器。
 *   parent: 从工作区根目录开始的相对路径。
 *   signal: 切换路径、工作区或关闭面板时中止读取。
 */
export async function listDirectory(
  request: typeof fetch,
  url: WorkspaceUrl,
  parent: string,
  signal: AbortSignal,
): Promise<FileEntry[]> {
  const res = await request(url("files", { path: parent, details: "true" }), { signal, cache: "no-store" })
  if (!res.ok) throw new Error(await fileError(res, "暂时无法读取目录。"))
  const entries: Listing[] = await res.json()
  return entries.map(entry => {
    const path = joinPath(parent, entry.name)
    const role = /^memory(\/|$)/i.test(path) ? "memory" : entry.role ?? "regular"
    const permissions = entry.permissions ?? {
      read: true, download: false, create: false, rename: false, move: false, copy: false, delete: false,
    }
    return { ...entry, path, role, size: entry.size ?? null, permissions }
  }).filter(item => item.role !== "upload" && (parent || item.name.toLowerCase() !== "user_upload"))
}
