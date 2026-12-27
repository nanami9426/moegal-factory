import type { ExecutionEnvironment } from "@/auth/session"
import { isModelOption, type ModelOption } from "@/models/use-model-catalog"
import { isDetail, sessionPath, type SessionDetail, type UploadRef, isUpload } from "./session"

export interface Submission {
  scope?: string
  environment?: ExecutionEnvironment
  attachments?: UploadRef[]
  id: string
  user: string
  model: ModelOption
  switched_from?: ModelOption | null
  create: boolean
  attempt: number
  workspaceId?: string | null
  sentAt: string
  timezone?: string
  queueExpected?: boolean
  uncertain?: "restored-draft" | "keep-draft"
}

export function isSubmission(value: unknown): value is Submission {
  return !!value && typeof value === "object"
    && "id" in value && typeof value.id === "string" && "user" in value && typeof value.user === "string"
    && (!("attachments" in value) || (Array.isArray(value.attachments) && value.attachments.every(isUpload)))
    && "model" in value && isModelOption(value.model) && "create" in value && typeof value.create === "boolean"
    && (!("switched_from" in value) || value.switched_from === null || isModelOption(value.switched_from))
    && (!("workspaceId" in value) || value.workspaceId == null || typeof value.workspaceId === "string")
    && (!("timezone" in value) || typeof value.timezone === "string")
    && "attempt" in value && Number.isInteger(value.attempt) && "sentAt" in value && typeof value.sentAt === "string"
}

export function includesSubmission(detail: SessionDetail, pending: Submission) {
  const sameChoice = (model: ModelOption) => model.id === pending.model.id
    && model.reasoning_effort === pending.model.reasoning_effort
  const match = (files?: UploadRef[]) => JSON.stringify((files ?? []).map(f => f.id)) === JSON.stringify((pending.attachments ?? []).map(f => f.id))
  if (pending.create && (detail.workspace_id ?? null) !== (pending.workspaceId ?? null)) return false
  if (pending.attempt === 1 && detail.queued_messages?.some(item =>
    item.id === pending.id && match(item.attachments) && item.user === pending.user && sameChoice(item.model))) return true
  return detail.turns.some(turn => turn.id === pending.id && match(turn.attachments) && ((turn.attempt ?? 1) > pending.attempt
    || ((turn.attempt ?? 1) === pending.attempt && turn.user === pending.user && sameChoice(turn.model))))
}

type SubmissionReceipt =
  | { kind: "confirmed"; detail: SessionDetail }
  | { kind: "deleted" }
  | { kind: "cancelled" }
  | { kind: "rejected"; status: number; modelUnavailable: boolean; effortUnavailable: boolean; message?: string }

export async function submitTurn(request: typeof fetch, id: string, submission: Submission, signal: AbortSignal): Promise<SubmissionReceipt> {
  const response = await request(sessionPath(id) + "/turns/" + encodeURIComponent(submission.id), {
    method: "PUT", headers: { "Content-Type": "application/json" }, signal,
    body: JSON.stringify({ execution_environment: submission.environment, message: submission.user, attachment_ids: submission.attachments?.length ? submission.attachments.map(f => f.id) : undefined,
      model: submission.model.id, reasoning_effort: submission.model.reasoning_effort, timezone: submission.timezone,
      create_session: submission.create, workspace_id: submission.create ? submission.workspaceId ?? undefined : undefined,
      attempt: submission.attempt }),
  })
  const data = await response.json().catch(() => null)
  if (response.ok && isDetail(data, id) && includesSubmission(data, submission)) {
    return { kind: "confirmed", detail: data }
  }
  if (response.status === 410) return { kind: "deleted" }
  if (response.status === 409 && data?.detail?.code === "message_cancelled") return { kind: "cancelled" }
  if ([403, 404, 409, 413, 422].includes(response.status)) {
    const effortUnavailable = response.status === 422 && data?.detail?.code === "effort_unavailable"
    return { kind: "rejected", status: response.status, effortUnavailable,
      message: effortUnavailable ? "该模型不支持所选思考强度，请重新选择。"
        : submission.attachments?.length && typeof data?.detail === "string" ? data.detail : undefined,
      modelUnavailable: response.status === 422 && data?.detail?.code === "model_unavailable" }
  }
  throw new Error("Unconfirmed submission")
}
