import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react"
import { useNavigate } from "react-router"
import { useAccount } from "@/auth/session"
import { supportsImages, useModelCatalog } from "@/models/use-model-catalog"
import { supportsEffort, type Effort } from "@/models/effort"
import { numberedAttachments } from "@/workspaces/uploads"
import type { useProjects } from "@/workspaces/use-projects"
import { byActivity, isDetail, isStopReceipt, sessionPath, type SessionDetail, type UploadRef, type StopReceipt, type Turn } from "./session"
import { includesSubmission, submitTurn, type Submission } from "./submissions"
import { fixedLocation } from "@/api/client"
import { useTabState } from "./tab-state"
import { useSessionStream } from "./use-session-stream"
import { useSessions } from "./use-sessions"
import { chatPath } from "./chat-path"

type DetailStatus = "ready" | "loading" | "error" | "missing" | "deleted"

function firstTitle(user: string) {
  const chars = Array.from(user.trim().replace(/\s+/gu, " "))
  return chars.slice(0, 24).join("") + (chars.length > 24 ? "…" : "")
}

/**
 * 快照负责划分思考和工具步骤，流式增量只补到当前段，正文可从首个增量开始。
 * @param turn 正在生成的轮次。
 * @param field 兼容旧快照的思考或回复字段。
 * @param text 本次收到的新增文本。
 */
function appendDelta(turn: Turn, field: "assistant" | "thinking", text: string): Turn {
  const next = { ...turn, [field]: (turn[field] ?? "") + text }
  const timeline = turn.timeline
  if (!timeline?.length) return next
  const kind = field === "assistant" ? "text" : "thinking"
  const last = timeline[timeline.length - 1]
  next.timeline = last.kind === kind
    ? [...timeline.slice(0, -1), { ...last, text: last.text + text }]
    : [...timeline, { kind, text }]
  return next
}

/**
 * 管理当前聊天、历史列表和本标签页的草稿及待确认提交。
 * @param projects 项目删除状态，用于清理已被删除项目的聊天。
 * @param workspaceId 当前项目 ID，普通聊天为 null。
 * @param id 当前聊天 ID，没有选中聊天时为 null。
 * @param settings 是否处于设置页；此时没有选中聊天，但仍处理待确认提交。
 * @returns 当前聊天状态、历史列表和聊天相关操作。
 */
export function useChat(
  projects: Pick<ReturnType<typeof useProjects>, "removed">,
  workspaceId: string | null,
  id: string | null,
  settings: boolean,
) {
  const { user, request: accountFetch, updateModelEffort, source, scope } = useAccount()
  const [savingEffort, setSavingEffort] = useState(false)
  const [effortError, setEffortError] = useState<string | null>(null)
  const environment = fixedLocation[source]
  const { tab, current, save, storageUnavailable } = useTabState(scope, environment)
  // 新建会话还没有 ID。普通聊天和各项目保留各自的输入和附件。
  const draftKey = useCallback((project?: string | null) =>
    environment && project ? "project." + project : "home", [environment])
  const homeDraftKey = draftKey(workspaceId)
  const navigate = useNavigate()
  // 异步回执和跨标签页事件需要读取此刻的地址，不能使用发起请求时的路由。
  const route = useRef({ id, workspaceId, settings, navigate })
  useLayoutEffect(() => { route.current = { id, workspaceId, settings, navigate } }, [id, workspaceId, settings, navigate])
  const goTo = useCallback((project: string | null, session: string | null, replace = false) => {
    const from = route.current
    // 设置页和普通聊天首页的两个 ID 都为 null，但仍须离开设置页。
    if (!from.settings && from.id === session && from.workspaceId === project) return
    route.current = { ...from, id: session, workspaceId: project, settings: false }
    void from.navigate(chatPath(project, session), {
      replace, state: project || session ? { accountScope: scope } : null,
    })
  }, [scope])
  const [detail, setDetail] = useState<SessionDetail | null>(null)
  const [read, setRead] = useState<{ id: string; status: DetailStatus } | null>(null)
  const detailStatus = id ? (read?.id === id ? read.status : "loading") : "ready"
  const [errors, setErrors] = useState<Record<string, string>>({})
  const detailRequest = useRef<AbortController | null>(null)
  const sends = useRef(new Map<string, AbortController>())
  const deletions = useRef<BroadcastChannel | null>(null)
  const compactChanges = useRef<BroadcastChannel | null>(null)
  const selected = detail?.session_id === id ? detail : null
  // 同一聊天可以被拼进错误的项目地址。先比较服务端的实际归属，再展示正文或订阅事件。
  const correctPath = selected && (selected.workspace_id ?? null) !== workspaceId
    ? chatPath(selected.workspace_id ?? null, selected.session_id) : null
  const visible = correctPath ? null : selected
  const compactPending = visible?.compaction_status === "queued" || visible?.compaction_status === "running"
  const needsStream = !!visible && detailStatus === "ready"
    && (visible.title_pending || visible.tasks_pending || visible.last_stop?.outcome === "stopping"
      || compactPending || !!visible.queued_messages?.length || visible.turns.some(turn => turn.status === "streaming"))
  const history = useSessions(needsStream ? id : null)
  const { upsert, remove, wasRemoved, refresh: refreshHistory } = history
  const models = useModelCatalog()
  const refreshModels = models.refresh

  const forgetSession = useCallback((id: string, leaveChat = true) => {
    remove(id)
    sends.current.get(id)?.abort()
    sends.current.delete(id)
    const state = current.current
    const drafts = { ...state.drafts }
    const outbox = { ...state.outbox }
    delete drafts[id]
    delete outbox[id]
    const attachments = { ...state.attachments }
    delete attachments[id]
    save({ ...state, drafts, attachments, outbox })
    setErrors(previous => {
      const next = { ...previous }
      delete next[id]
      return next
    })
    if (route.current.id === id) {
      detailRequest.current?.abort()
      setDetail(null)
      setRead({ id, status: "deleted" })
      if (leaveChat) goTo(route.current.workspaceId, null, true)
    }
  }, [remove, save, goTo])

  const handledRemovals = useRef(projects.removed)
  useEffect(() => {
    // 收到删除通知时退出当前项目；之后用「后退」重访旧链接时应显示 404。
    const active = route.current.workspaceId
    if (active && projects.removed.has(active) && !handledRemovals.current.has(active)) goTo(null, null, true)
    if (environment && handledRemovals.current !== projects.removed) {
      const state = current.current
      const drafts = { ...state.drafts }
      const attachments = { ...state.attachments }
      for (const project of projects.removed) {
        delete drafts[draftKey(project)]
        delete attachments[draftKey(project)]
      }
      save({ ...state, drafts, attachments })
    }
    handledRemovals.current = projects.removed
    for (const session of history.sessions) {
      if (session.workspace_id && projects.removed.has(session.workspace_id)) forgetSession(session.session_id)
    }
    for (const [id, pending] of Object.entries(current.current.outbox)) {
      if (pending.workspaceId && projects.removed.has(pending.workspaceId)) forgetSession(id)
    }
  }, [projects.removed, history.sessions, forgetSession, goTo, draftKey, environment, save])

  useEffect(() => {
    if (typeof BroadcastChannel === "undefined") return
    const channel = new BroadcastChannel("moegal.deleted-sessions." + scope)
    deletions.current = channel
    channel.onmessage = event => { if (typeof event.data === "string") forgetSession(event.data) }
    return () => {
      deletions.current = null
      channel.close()
    }
  }, [forgetSession, scope])

  async function deleteSession(id: string) {
    const response = await accountFetch(sessionPath(id), { method: "DELETE" })
    if (response.status !== 204) throw new Error("Delete failed")
    forgetSession(id)
    deletions.current?.postMessage(id)
  }

  const applyDetail = useCallback((data: SessionDetail) => {
    if (wasRemoved(data.session_id)) return
    upsert(data)
    let state = current.current
    const id = data.session_id
    const pending = state.outbox[id]
    // SSE 快照可能比 PUT 的响应先到，两者确认的是同一条提交。
    if (pending && includesSubmission(data, pending)) {
      const outbox = { ...state.outbox }
      delete outbox[id]
      state = { ...state, outbox }
      if (pending.uncertain === "restored-draft" && state.drafts[id]?.trim() === pending.user) {
        const drafts = { ...state.drafts }
        delete drafts[id]
        state = { ...state, drafts }
      }
      save(state)
      setErrors(previous => ({ ...previous, [id]: "" }))
      sends.current.get(id)?.abort()
      sends.current.delete(id)
    }
    if (route.current.id !== id) return
    setDetail(data)
    setRead({ id, status: "ready" })
    if ((data.workspace_id ?? null) !== route.current.workspaceId) return
    const last = data.turns.filter(turn => !turn.task_update).at(-1)
    const chosen = state.modelSessionId === id ? state.modelId : undefined
    if (last?.error === "model_unavailable" && (chosen === undefined || chosen === last.model.id)) {
      save({ ...state, modelSessionId: id, modelId: null, modelPreview: false })
      void refreshModels()
    } else if (chosen === undefined && last) {
      const model = !last.status || last.status === "completed" ? data.last_reply_model ?? last.model : last.model
      save({ ...state, modelSessionId: id, modelId: model.id, modelPreview: false })
    }
  }, [upsert, save, refreshModels, wasRemoved])

  const loadDetail = useCallback(async (id: string) => {
    detailRequest.current?.abort()
    const request = new AbortController()
    detailRequest.current = request
    try {
      const response = await accountFetch(sessionPath(id), { signal: request.signal, cache: "no-store" })
      if (request.signal.aborted || route.current.id !== id) return
      if (response.status === 404 || response.status === 422) {
        const body = await response.json().catch(() => null)
        if (request.signal.aborted || route.current.id !== id) return
        const pending = current.current.outbox[id]
        if (body?.detail?.code === "session_deleted") forgetSession(id, false)
        else if (!pending?.create || (pending.workspaceId ?? null) !== route.current.workspaceId) {
          setDetail(null)
          setRead({ id, status: "missing" })
        }
        return
      }
      if (!response.ok) throw new Error("Session unavailable")
      const data = await response.json()
      if (!isDetail(data, id)) throw new Error("Invalid conversation")
      if (!request.signal.aborted && route.current.id === id) applyDetail(data)
    } catch {
      if (!request.signal.aborted && route.current.id === id) setRead({ id, status: "error" })
    }
  }, [accountFetch, applyDetail, forgetSession])

  useEffect(() => {
    const refresh = () => { if (route.current.id) void loadDetail(route.current.id) }
    window.addEventListener("moegal-upload-deleted", refresh)
    return () => window.removeEventListener("moegal-upload-deleted", refresh)
  }, [loadDetail])

  const put = useCallback(async (id: string, submission: Submission) => {
    if (sends.current.has(id)) return
    const controller = new AbortController()
    sends.current.set(id, controller)
    setErrors(previous => ({ ...previous, [id]: "" }))
    try {
      const receipt = await submitTurn(accountFetch, id, submission, controller.signal)
      if (controller.signal.aborted) return
      const state = current.current
      if (receipt.kind === "confirmed") {
        if (route.current.id === id) detailRequest.current?.abort()
        applyDetail(receipt.detail)
      } else if (receipt.kind === "deleted") {
        forgetSession(id)
      } else if (receipt.kind === "cancelled") {
        const outbox = { ...state.outbox }
        delete outbox[id]
        save({ ...state, outbox })
        if (route.current.id === id) void loadDetail(id)
      } else {
        const { status, modelUnavailable: unavailable } = receipt
        const outbox = { ...state.outbox }
        delete outbox[id]
        const rejectedNew = submission.create && status !== 409
        const active = route.current.id === id && route.current.workspaceId === (submission.workspaceId ?? null)
        const original = draftKey(submission.workspaceId)
        const rollback = rejectedNew && active && !state.drafts[original]
        if (rejectedNew && !rollback) outbox[id] = submission
        const target = rollback ? original : id
        save({ ...state, outbox, attachments: { ...state.attachments, [target]: state.attachments?.[target]?.length ? state.attachments[target] : submission.attachments ?? [] }, drafts: { ...state.drafts, [target]: state.drafts[target] || submission.user },
          modelSessionId: rollback ? null : state.modelSessionId,
          modelId: unavailable && active ? null : state.modelId })
        if (active) {
          if (rollback) {
            setDetail(null)
            goTo(submission.workspaceId ?? null, null, true)
          }
          else if (status === 404) setRead({ id, status: "missing" })
          else if (status === 409) void loadDetail(id)
        }
        if (unavailable || receipt.effortUnavailable) void refreshModels()
        if (rejectedNew && !rollback) {
          setErrors(previous => ({ ...previous, [id]: "提问尚未送达，请检查后重试。" }))
        } else if (rollback && status === 404 && submission.workspaceId) {
          setErrors(previous => ({ ...previous, [target]: "项目不可用，请重新选择项目。" }))
        } else if (!unavailable && status !== 404) {
          const notice = receipt.message || (status === 409 ? "会话已更新，请核对消息后重试。" : "提问尚未送达，请检查后重试。")
          setErrors(previous => ({ ...previous, [target]: notice }))
        }
        void refreshHistory()
      }
    } catch {
      if (!controller.signal.aborted) {
        const state = current.current
        const restored = !state.drafts[id] || state.outbox[id]?.uncertain === "restored-draft"
        save({ ...state, drafts: { ...state.drafts, [id]: state.drafts[id] || submission.user },
          outbox: { ...state.outbox, [id]: { ...submission, uncertain: restored ? "restored-draft" : "keep-draft" } } })
        setErrors(previous => ({ ...previous, [id]: "暂时无法确认消息是否送达，请重试。" }))
        if (route.current.id === id) void loadDetail(id)
      }
    } finally {
      if (sends.current.get(id) === controller) sends.current.delete(id)
    }
  }, [accountFetch, applyDetail, draftKey, forgetSession, goTo, loadDetail, refreshHistory, refreshModels, save])

  useEffect(() => {
    save(current.current)
    for (const [id, submission] of Object.entries(current.current.outbox)) void put(id, submission)
    const active = sends.current
    return () => {
      for (const controller of active.values()) controller.abort()
      active.clear()
    }
  }, [put, save])

  useEffect(() => {
    const pending = id ? current.current.outbox[id] : undefined
    setDetail(null)
    setRead(id ? { id, status: "loading" } : null)
    // 本标签页刚创建的聊天可能还没落库。仅在原项目地址等待首条 PUT，其余地址照常核验。
    if (id && !(pending?.create && (pending.workspaceId ?? null) === workspaceId)) void loadDetail(id)
    return () => detailRequest.current?.abort()
  }, [id, workspaceId, loadDetail])

  useSessionStream(needsStream ? id : null, {
    isSelected: sessionId => route.current.id === sessionId && route.current.workspaceId === workspaceId,
    onSnapshot: data => {
      detailRequest.current?.abort()
      applyDetail(data)
    },
    onDelta: (sessionId, turnId, field, text) => {
      setDetail(previous => previous?.session_id === sessionId ? { ...previous, turns: previous.turns.map(turn =>
        turn.id === turnId && turn.status === "streaming" ? appendDelta(turn, field, text) : turn,
      ) } : previous)
    },
    onDeleted: forgetSession,
    onDisconnect: loadDetail,
  })

  const defaultId = models.catalog?.default_model
  const chosen = tab.modelSessionId === id ? tab.modelId : undefined
  const modelId = chosen === undefined ? defaultId : chosen
  // 仅对主动隐藏的模型自动切换。上游下架或请求被拒时沿用手动重选逻辑。
  const hidden = !!modelId && user.hidden_model_ids?.includes(modelId)
  const options = models.visibleModels
  const selectedModel = hidden
    ? options.find(item => item.id === defaultId) ?? options[0]
    : options.find(item => item.id === modelId)
  const preferred = selectedModel && user.model_efforts?.[selectedModel.id]
  const invalidEffort = !!preferred && !supportsEffort(selectedModel?.effort, preferred)
  const effort = invalidEffort ? undefined : preferred

  async function selectEffort(next: Effort | null): Promise<void> {
    if (!selectedModel || savingEffort) return
    setSavingEffort(true)
    setEffortError(null)
    try {
      await updateModelEffort(selectedModel.id, next)
    } catch {
      setEffortError(selectedModel.id)
      void refreshModels()
    } finally {
      setSavingEffort(false)
    }
  }

  useEffect(() => {
    // 先等聊天快照恢复上次所选模型，避免设置页或加载中的默认值覆盖会话选择。
    if (!hidden || !selectedModel || settings || detailStatus !== "ready" || current.current !== tab) return
    save({ ...tab, modelSessionId: id, modelId: selectedModel.id, modelPreview: "automatic" })
  }, [hidden, selectedModel, settings, detailStatus, current, tab, save, id])
  const key = id ?? homeDraftKey
  const draft = tab.drafts[key] ?? ""
  const error = errors[key] ?? ""
  const pending = id ? tab.outbox[id] : undefined
  const unconfirmed = pending && (pending.workspaceId ?? null) === workspaceId ? pending : undefined
  const lastReply = visible?.last_reply_model === undefined
    ? visible?.turns.filter(turn => !turn.task_update && (!turn.status || turn.status === "completed")).at(-1)?.model
    : visible.last_reply_model
  const modelPreview = tab.modelPreview && tab.modelSessionId === id && lastReply && selectedModel && lastReply.id !== selectedModel.id
    ? { from: lastReply, to: selectedModel } : undefined
  const turns = [...(visible?.turns ?? [])]
  let provisionalTurnId: string | undefined
  if (unconfirmed && !error && !unconfirmed.queueExpected) {
    const optimistic: Turn = { ...unconfirmed, created_at: unconfirmed.sentAt, status: "streaming", assistant: "" }
    const index = turns.findIndex(t => t.id === unconfirmed.id)
    if (index < 0) {
      turns.push(optimistic)
      provisionalTurnId = optimistic.id
    }
    else if ((turns[index].attempt ?? 1) < unconfirmed.attempt) turns[index] = { ...turns[index], ...optimistic, created_at: turns[index].created_at }
  }
  const stopping = visible?.last_stop?.outcome === "stopping"
  const busy = stopping || compactPending || (!!unconfirmed && !error) || !!visible?.queued_messages?.length || turns.some(t => t.status === "streaming")

  useEffect(() => {
    if (typeof BroadcastChannel === "undefined") return
    const channel = new BroadcastChannel("moegal.compaction." + scope)
    compactChanges.current = channel
    channel.onmessage = event => { if (event.data === route.current.id) void loadDetail(event.data) }
    return () => { compactChanges.current = null; channel.close() }
  }, [scope, loadDetail])

  async function compactContext() {
    if (!id || !selectedModel) return
    const previous = current.current
    const requestId = previous.compactRequests?.[id] ?? crypto.randomUUID()
    save({ ...previous, compactRequests: { ...previous.compactRequests, [id]: requestId } })
    const response = await accountFetch(sessionPath(id) + "/compact", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ request_id: requestId, model: selectedModel.id }),
    })
    if (!response.ok) throw new Error("压缩请求未确认，请重试。")
    const state = current.current
    const compactRequests = { ...state.compactRequests }
    delete compactRequests[id]
    const drafts = { ...state.drafts }
    if (drafts[id] === draft) delete drafts[id]
    save({ ...state, compactRequests, drafts })
    compactChanges.current?.postMessage(id)
    if (route.current.id === id) await loadDetail(id)
  }

  async function stopChat(operation: string): Promise<StopReceipt> {
    if (!id) throw new Error("会话不存在。")
    const response = await accountFetch(sessionPath(id) + "/stops/" + encodeURIComponent(operation), { method: "PUT" })
    if (!response.ok) throw new Error("暂时无法确认中止结果，请重试。")
    const receipt = await response.json()
    if (!isStopReceipt(receipt)) throw new Error("无法读取中止结果。")
    if (route.current.id === id) {
      // SSE 可能比 HTTP 回执先到，已经确认的最终状态不能退回“正在中止”。
      setDetail(previous => previous?.session_id === id && !(previous.last_stop?.id === receipt.id
        && previous.last_stop.outcome !== "stopping") ? { ...previous, last_stop: receipt } : previous)
      void loadDetail(id)
    }
    return receipt
  }

  async function cancelQueued(messageId: string, restore: boolean) {
    if (!id) return false
    const message = visible?.queued_messages?.find(item => item.id === messageId)
    if (!message) return false
    const response = await accountFetch(sessionPath(id) + "/queued-messages/" + encodeURIComponent(messageId), { method: "DELETE" })
    if (response.status === 409) {
      if (route.current.id === id) void loadDetail(id)
      throw new Error("消息已开始处理。")
    }
    if (!response.ok) throw new Error("取消失败，请重试。")
    const state = current.current
    if (restore && !wasRemoved(id)) save({ ...state, attachments: { ...state.attachments, [id]: message.attachments?.filter(f => !f.deleted) ?? [] }, drafts: { ...state.drafts, [id]: message.user } })
    if (route.current.id === id) {
      setDetail(previous => previous?.session_id === id ? { ...previous,
        queued_messages: previous.queued_messages?.filter(item => item.id !== messageId) } : previous)
    }
    return route.current.id === id
  }

  function setDraft(value: string) {
    const state = current.current
    const key = route.current.id ?? draftKey(route.current.workspaceId)
    const outbox = state.outbox[key]?.uncertain === "restored-draft"
      ? { ...state.outbox, [key]: { ...state.outbox[key], uncertain: "keep-draft" as const } } : state.outbox
    save({ ...state, outbox, drafts: { ...state.drafts, [key]: value } })
    if (!unconfirmed) setErrors(previous => ({ ...previous, [key]: "" }))
  }

  function selectWorkspace(workspaceId: string | null) {
    if (route.current.id) return
    goTo(workspaceId, null)
    setErrors(previous => ({ ...previous, [draftKey(workspaceId)]: "" }))
  }

  function newChat(workspaceId: string | null, { keepDraft = false } = {}) {
    const state = current.current
    const drafts = { ...state.drafts }
    const target = draftKey(workspaceId)
    if (!keepDraft) drafts[target] = ""
    save({ ...state, drafts, attachments: { ...state.attachments, [target]: keepDraft ? state.attachments?.[target] ?? [] : [] }, modelSessionId: null, modelId: chosen, modelPreview: false })
    goTo(workspaceId, null)
    setErrors(previous => ({ ...previous, [draftKey(workspaceId)]: "" }))
  }

  function send(retry?: Turn) {
    const state = current.current
    const sessionId = id ?? crypto.randomUUID()
    const saved = state.outbox[sessionId]
    if (saved?.uncertain && error && !retry) {
      void put(sessionId, saved)
      return
    }
    const attachments = retry?.attachments ?? state.attachments?.[key] ?? []
    const user = retry?.user ?? draft.trim()
    if (!selectedModel || savingEffort || (!user && !attachments.length) || (retry && busy) || (saved && !error) || sends.current.has(sessionId)
      || (detailStatus !== "ready" && !saved)) return
    if (attachments.some(f => f.image_error || (f.media_type && !f.deleted && !supportsImages(selectedModel)))) {
      setErrors(previous => ({ ...previous, [key]: "当前模型无法读取这些图片，请切换视觉模型或重新上传。" }))
      return
    }
    const submission: Submission = {
      scope: environment ? scope : undefined, environment,
      id: retry?.id ?? saved?.id ?? crypto.randomUUID(), user, attachments: retry ? attachments : numberedAttachments(attachments),
      model: effort ? { ...selectedModel, reasoning_effort: effort } : selectedModel,
      switched_from: lastReply && lastReply.id !== selectedModel.id ? lastReply : null,
      create: saved?.create ?? !id, attempt: retry ? (retry.attempt ?? 1) + 1 : saved?.attempt ?? 1,
      workspaceId: saved ? saved.workspaceId : workspaceId,
      queueExpected: saved?.queueExpected ?? (busy && !retry),
      sentAt: saved?.sentAt ?? new Date().toISOString(),
      timezone: saved?.timezone ?? Intl.DateTimeFormat().resolvedOptions().timeZone,
    }
    const drafts = { ...state.drafts }
    if (!retry) {
      if (id) delete drafts[id]
      else drafts[homeDraftKey] = ""
    }
    save({ ...state, attachments: { ...state.attachments, [key]: retry ? state.attachments?.[key] ?? [] : [] }, modelSessionId: sessionId, modelId: selectedModel.id, modelPreview: false, drafts,
      outbox: { ...state.outbox, [sessionId]: submission } })
    if (!id) goTo(workspaceId, sessionId)
    void put(sessionId, submission)
  }

  const provisional = Object.entries(tab.outbox)
    .filter(([key, pending]) => pending.create && !history.sessions.some(row => row.session_id === key))
    .map(([key, pending]) => ({ session_id: key, workspace_id: pending.workspaceId, title: firstTitle(pending.user || pending.attachments?.[0]?.name || "新对话"), updated_at: pending.sentAt, title_pending: true }))

  return {
    attachments: tab.attachments?.[key] ?? [],
    setAttachments: (change: (files: UploadRef[]) => UploadRef[]) => {
      const state = current.current
      save({ ...state, attachments: { ...state.attachments, [key]: change(state.attachments?.[key] ?? []) } })
    },
    sessionId: id, workspaceId, correctPath, verified: !!visible || !!unconfirmed?.create,
    turns, provisionalTurnId, draft, busy, error, contextUsage: visible?.context_usage, detailStatus: unconfirmed?.create ? "ready" : detailStatus, storageUnavailable,
    submitting: !!unconfirmed && !error,
    needsDeliveryRetry: !!error && !!unconfirmed?.uncertain && draft.trim() !== unconfirmed.user,
    queuedMessages: visible?.queued_messages ?? [], cancelQueued, stopChat, lastStop: visible?.last_stop,
    compactContext, compactPending, compactionStatus: visible?.compaction_status, lastCompaction: visible?.last_compaction,
    hasLiveReply: visible?.turns.some(turn => turn.status === "streaming"),
    setDraft, newChat, selectWorkspace, deleteSession, send: () => send(), retryTurn: (turn: Turn) => send(turn),
    history: { ...history, sessions: provisional.length ? byActivity([...provisional, ...history.sessions]) : history.sessions },
    models, selectedModel, modelPreview,
    effort, selectEffort, savingEffort, invalidEffort, effortSaveFailed: effortError === selectedModel?.id,
    autoSwitched: tab.modelSessionId === id && tab.modelPreview === "automatic" && !modelPreview,
    tasksLoaded: !!visible || !!unconfirmed?.create, unattachedTasks: visible?.unattached_tasks ?? [],
    selectModel: (modelId: string) => save({ ...current.current, modelSessionId: id, modelId, modelPreview: true }),
    reloadDetail: async () => { if (id && route.current.id === id) await loadDetail(id) },
  }
}
