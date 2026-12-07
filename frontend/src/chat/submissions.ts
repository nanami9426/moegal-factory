import { isModelOption, type ModelOption } from "@/models/use-model-catalog"
import { isDetail, sessionPath, type SessionDetail } from "./session"

export interface Submission {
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
    && "model" in value && isModelOption(value.model) && "create" in value && typeof value.create === "boolean"
    && (!("switched_from" in value) || value.switched_from === null || isModelOption(value.switched_from))
    && (!("workspaceId" in value) || value.workspaceId == null || typeof value.workspaceId === "string")
    && (!("timezone" in value) || typeof value.timezone === "string")
    && "attempt" in value && Number.isInteger(value.attempt) && "sentAt" in value && typeof value.sentAt === "string"
}

export function includesSubmission(detail: SessionDetail, pending: Submission) {
  if (pending.create && (detail.workspace_id ?? null) !== (pending.workspaceId ?? null)) return false
  if (pending.attempt === 1 && detail.queued_messages?.some(item =>
    item.id === pending.id && item.user === pending.user && item.model.id === pending.model.id)) return true
  return detail.turns.some(turn => turn.id === pending.id && ((turn.attempt ?? 1) > pending.attempt
    || ((turn.attempt ?? 1) === pending.attempt && turn.user === pending.user && turn.model.id === pending.model.id)))
}

type SubmissionReceipt =
  | { kind: "confirmed"; detail: SessionDetail }
  | { kind: "deleted" }
  | { kind: "cancelled" }
  | { kind: "rejected"; status: number; modelUnavailable: boolean }

export async function submitTurn(request: typeof fetch, id: string, submission: Submission, signal: AbortSignal): Promise<SubmissionReceipt> {
  const response = await request(sessionPath(id) + "/turns/" + encodeURIComponent(submission.id), {
    method: "PUT", headers: { "Content-Type": "application/json" }, signal,
    body: JSON.stringify({ message: submission.user, model: submission.model.id, timezone: submission.timezone,
      create_session: submission.create, workspace_id: submission.create ? submission.workspaceId ?? undefined : undefined,
      attempt: submission.attempt }),
  })
  const data = await response.json().catch(() => null)
  if (response.ok && isDetail(data, id) && includesSubmission(data, submission)) {
    return { kind: "confirmed", detail: data }
  }
  if (response.status === 410) return { kind: "deleted" }
  if (response.status === 409 && data?.detail?.code === "message_cancelled") return { kind: "cancelled" }
  if ([404, 409, 422].includes(response.status)) {
    return { kind: "rejected", status: response.status,
      modelUnavailable: response.status === 422 && data?.detail?.code === "model_unavailable" }
  }
  throw new Error("Unconfirmed submission")
}
