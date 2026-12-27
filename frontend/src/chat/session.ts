import type { ExecutionEnvironment } from "@/auth/session"
import { isModelOption, type ModelOption } from "@/models/use-model-catalog"

export interface Execution {
  id: string
  execution_environment?: ExecutionEnvironment
  command: string
  description?: string
  preamble?: string | null
  status: "running" | "completed" | "interrupted" | "failed"
  stdout: string
  stderr: string
  exit_code: number | null
  truncated: boolean
}

export interface WebCard {
  id: string
  kind: "search" | "fetch"
  status: "running" | "completed" | "interrupted" | "failed"
  queries: string[]
  sources: { url: string; title: string; snippet: string }[]
  warnings: string[]
  error: string | null
  characters: number
  truncated: boolean
}

export interface TaskNotice {
  at: string
  turn_id: string | null
  attempt: number
  activity_index: number
  text_offset: number
}

export interface BackgroundTask {
  kind?: string
  execution_environment?: ExecutionEnvironment
  list_hidden?: boolean
  ended_by?: "user" | "agent" | null
  ended_by_user?: boolean
  notice?: TaskNotice | null
  queued_at?: number | null
  id: string
  description: string
  command: string
  state: "submitting" | "queued" | "starting" | "running" | "completed" | "failed" | "timed_out" | "interrupted" | "cancelled"
  created: number
  queued: boolean
  admitted: number | null
  started: number | null
  progress?: number | null
  stage?: { name: string; completed: number; total: number } | null
  cancel_requested: boolean
  result: Record<string, unknown> | null
}

export interface UploadRef {
  id: string
  execution_environment?: ExecutionEnvironment
  name: string
  size: number
  deleted?: boolean
  media_type?: string
  width?: number
  height?: number
  image_index?: number
  image_error?: string
}

export function isUpload(value: unknown): value is UploadRef {
  if (!value || typeof value !== "object") return false
  const f = value as Partial<UploadRef>
  return typeof f.id === "string" && typeof f.name === "string" && typeof f.size === "number"
    && (f.execution_environment === undefined || f.execution_environment === "sandbox" || f.execution_environment === "windows")
    && (f.media_type === undefined || typeof f.media_type === "string")
    && (f.image_error === undefined || typeof f.image_error === "string")
    && [f.width, f.height, f.image_index].every(n => n === undefined || (Number.isSafeInteger(n) && n > 0))
}

type ActivityRef = { kind: "command" | "task" | "web"; id: string }

export type TimelineItem =
  | { kind: "thinking"; text: string; started_at?: string | null }
  | { kind: "text"; text: string }
  | { kind: "tool"; name: string }
  | ActivityRef

export interface Turn {
  attachments?: UploadRef[]
  created_at?: string
  activity?: (ActivityRef & { preamble: string })[]
  timeline?: TimelineItem[]
  web_cards?: WebCard[]
  task_update?: boolean
  waiting_for_tasks?: boolean
  waiting_task_ids?: string[]
  resumable?: boolean
  tasks?: BackgroundTask[]
  executions?: Execution[]
  id: string
  user: string
  assistant: string
  thinking?: string
  model: ModelOption
  switched_from?: ModelOption | null
  status?: "streaming" | "completed" | "failed"
  attempt?: number
  error?: string | null
  thinking_started_at?: string | null
}

export interface SessionSummary {
  session_id: string
  workspace_id?: string | null
  last_execution_environment?: ExecutionEnvironment
  title: string
  updated_at: string
  title_pending: boolean
}

export interface StopReceipt {
  id: string
  outcome: "stopping" | "stopped" | "finished" | "queue_cleared"
}

export function isStopReceipt(value: unknown): value is StopReceipt {
  return !!value && typeof value === "object" && "id" in value && typeof value.id === "string"
    && "outcome" in value && ["stopping", "stopped", "finished", "queue_cleared"].includes(String(value.outcome))
}

export interface SessionDetail extends SessionSummary {
  compaction_status?: "queued" | "running" | "completed" | "unchanged" | "failed" | null
  last_compaction?: CompactionStats | null
  context_usage?: ContextUsage | null
  last_reply_model?: ModelOption | null
  last_stop?: StopReceipt | null
  queued_messages?: QueuedMessage[]
  unattached_tasks?: BackgroundTask[]
  tasks_pending?: boolean
  turns: Turn[]
}

export interface CompactionStats {
  at: string
  trigger: "auto" | "overflow" | "manual"
  before_tokens: number
  after_tokens: number
}

export interface ContextUsage {
  model: ModelOption
  input_tokens: number
  output_tokens: number
  cache_read_tokens: number | null
  system_tokens: number | null
  tool_tokens: number | null
}

function isTokenCount(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0
}

function isContextUsage(value: unknown): value is ContextUsage {
  if (!value || typeof value !== "object") return false
  const usage = value as Partial<ContextUsage>
  return isModelOption(usage.model) && isTokenCount(usage.input_tokens) && isTokenCount(usage.output_tokens)
    && [usage.cache_read_tokens, usage.system_tokens, usage.tool_tokens].every(item => item === null || isTokenCount(item))
}

export interface QueuedMessage {
  attachments?: UploadRef[]
  id: string
  user: string
  model: ModelOption
}

export function isSummary(value: unknown): value is SessionSummary {
  return !!value && typeof value === "object"
    && "session_id" in value && typeof value.session_id === "string"
    && (!("workspace_id" in value) || value.workspace_id == null || typeof value.workspace_id === "string")
    && (!("last_execution_environment" in value) || value.last_execution_environment === "windows" || value.last_execution_environment === "sandbox")
    && "title" in value && typeof value.title === "string"
    && "updated_at" in value && typeof value.updated_at === "string"
    && Number.isFinite(Date.parse(value.updated_at))
    && "title_pending" in value && typeof value.title_pending === "boolean"
}

function isTimelineItem(value: unknown): value is TimelineItem {
  if (!value || typeof value !== "object" || !("kind" in value)) return false
  switch (value.kind) {
    case "thinking":
      return "text" in value && typeof value.text === "string"
        && (!("started_at" in value) || value.started_at === null
          || (typeof value.started_at === "string" && Number.isFinite(Date.parse(value.started_at))))
    case "text": return "text" in value && typeof value.text === "string"
    case "tool": return "name" in value && typeof value.name === "string"
    case "command":
    case "task":
    case "web": return "id" in value && typeof value.id === "string"
    default: return false
  }
}

export function isTurn(value: unknown): value is Turn {
  return !!value && typeof value === "object"
    && "id" in value && typeof value.id === "string"
    && "user" in value && typeof value.user === "string"
    && "assistant" in value && typeof value.assistant === "string"
    && (!("thinking" in value) || typeof value.thinking === "string")
    && (!("timeline" in value) || (Array.isArray(value.timeline) && value.timeline.every(isTimelineItem)))
    && "model" in value && isModelOption(value.model)
    && (!("switched_from" in value) || value.switched_from === null || isModelOption(value.switched_from))
    && (!("status" in value) || ["streaming", "completed", "failed"].includes(String(value.status)))
    && (!("attempt" in value) || (Number.isInteger(value.attempt) && Number(value.attempt) >= 1))
    && (!("thinking_started_at" in value) || value.thinking_started_at === null
      || (typeof value.thinking_started_at === "string" && Number.isFinite(Date.parse(value.thinking_started_at))))
}

export function isDetail(value: unknown, id: string): value is SessionDetail {
  return isSummary(value) && value.session_id === id
    && (!("compaction_status" in value) || value.compaction_status == null
      || ["queued", "running", "completed", "unchanged", "failed"].includes(String(value.compaction_status)))
    && (!("last_compaction" in value) || value.last_compaction == null || isCompaction(value.last_compaction))
    && (!("context_usage" in value) || value.context_usage == null || isContextUsage(value.context_usage))
    && (!("last_reply_model" in value) || value.last_reply_model === null || isModelOption(value.last_reply_model))
    && (!("last_stop" in value) || value.last_stop == null || isStopReceipt(value.last_stop))
    && (!("queued_messages" in value) || (Array.isArray(value.queued_messages) && value.queued_messages.every(
      item => item && typeof item.id === "string" && typeof item.user === "string" && isModelOption(item.model))))
    && "turns" in value && Array.isArray(value.turns) && value.turns.every(isTurn)
}

function isCompaction(value: unknown): value is CompactionStats {
  if (!value || typeof value !== "object") return false
  const stats = value as Partial<CompactionStats>
  return typeof stats.at === "string" && Number.isFinite(Date.parse(stats.at))
    && ["auto", "overflow", "manual"].includes(String(stats.trigger))
    && isTokenCount(stats.before_tokens) && isTokenCount(stats.after_tokens)
}

export function byActivity(rows: SessionSummary[]) {
  return rows.sort((a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at))
}

export function sessionPath(id: string) {
  return "/sessions/" + encodeURIComponent(id)
}
