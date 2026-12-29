import { useCallback, useEffect, useRef, useState } from "react"
import { ListTree, MessageCircle, RotateCcw } from "lucide-react"
import { useLocation, useNavigate, useParams } from "react-router"
import { NotFound } from "@/not-found"
import { ProfilePage } from "@/auth/ProfilePage"
import { ExecutionNotice, ExecutionSettings } from "@/auth/ExecutionSettings"
import { fixedLocation, type Source } from "@/api/client"
import { ChatLibraries, useLibraries } from "./libraries"
import { useAccount, useConnections } from "@/auth/session"

import { ChatComposer, MessageQueue } from "@/chat/chat-composer"
import { ContextUsageIndicator } from "@/chat/context-usage"
import { ChatShell } from "@/chat/chat-shell"
import { ChatThread } from "@/chat/chat-thread"
import { isActiveTask } from "./task-activity"
import { StopChatDialog, StopToast } from "./stop-chat"
import type { StopReceipt } from "./session"
import { TaskPanel } from "@/chat/task-panel"
import { TaskSidebar } from "@/chat/task-sidebar"
import { Trajectory } from "./trajectory"
import { TaskActionDialog, type TaskAction } from "@/chat/task-action-dialog"
import { ModelSelector } from "@/models/model-selector"
import { ModelSettings } from "@/models/model-settings"
import { ChatModelLabel, supportsImages } from "@/models/use-model-catalog"
import { Monogram } from "@/components/monogram"
import { QuoteSelection } from "@/components/ui/context-menu"

type SettingsTab = "profile" | "models" | "execution"

export function ChatPage({ settings }: { settings?: SettingsTab }) {
  const { workspaceId, sessionId } = useParams()
  if (sessionId && !/^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i.test(sessionId)) {
    return <NotFound message="找不到这段聊天" />
  }
  const page = { workspaceId: workspaceId?.toLowerCase() ?? null, sessionId: sessionId?.toLowerCase() ?? null }
  return <ChatLibraries page={{ ...page, settings: !!settings }}>
    <ChatView {...page} settings={settings} />
  </ChatLibraries>
}

/**
 * 共享聊天导航及标签页状态，切换到设置页时不卸载正在处理提交的聊天 Hook。
 * @param props.workspaceId 当前项目 ID。
 * @param props.sessionId 当前聊天 ID。
 * @param props.settings 当前设置子页，聊天页面不传。
 */
function ChatView({ workspaceId, sessionId, settings }: {
  workspaceId: string | null
  sessionId: string | null
  settings?: SettingsTab
}) {
  const { scope, source } = useAccount()
  const { defaultSource, cloudState, refreshCloud, requestLogin } = useConnections()
  const { libraries, current: { environment, projects, chat } } = useLibraries()
  const location = useLocation()
  const navigate = useNavigate()
  const inputRef = useRef<HTMLTextAreaElement>(null)
  const taskTrigger = useRef<HTMLButtonElement>(null)
  const traceTrigger = useRef<HTMLButtonElement>(null)
  const [traceSession, setTraceSession] = useState<string | null>(null)
  const sidebar = useRef<HTMLElement>(null)
  const origin = useRef<HTMLElement | null>(null)
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [action, setAction] = useState<TaskAction | null>(null)
  const [stopDialog, setStopDialog] = useState<string | null>(null)
  const [stopResult, setStopResult] = useState<StopReceipt | null>(null)
  const dismissToast = useCallback(() => setStopResult(null), [])
  const receipt = stopResult && chat.lastStop?.id === stopResult.id ? chat.lastStop : stopResult
  useEffect(() => {
    setSelectedId(null)
    setTraceSession(null)
    setAction(null)
    setStopDialog(null)
    setStopResult(null)
  }, [chat.sessionId])

  function showTask(id: string) {
    setTraceSession(null)
    origin.current = document.activeElement instanceof HTMLElement ? document.activeElement : null
    setSelectedId(id)
    sidebar.current?.focus({ preventScroll: true })
  }

  function closeSidebar() {
    setSelectedId(null)
    const target = origin.current?.isConnected ? origin.current : taskTrigger.current
    target?.focus({ preventScroll: true })
  }

  const hasMessages = chat.turns.length > 0 || chat.unattachedTasks.length > 0
  const showWelcome = !hasMessages && !chat.sessionId
  const readError = chat.detailStatus === "error"
  const { catalog, visibleModels, chatLabel, loading, error: catalogError, refresh } = chat.models
  const emptyCatalog = catalog !== null && !catalog.models.length
  const allHidden = !!catalog?.models.length && !visibleModels.length
  const missingModel = catalog !== null && !chat.selectedModel && !emptyCatalog && !allHidden
  const pickerDisabled = chat.submitting || chat.lastStop?.outcome === "stopping" || chat.detailStatus !== "ready"

  function startOver(workspaceId: string | null, target: Source = workspaceId ? source : defaultSource) {
    const destination = libraries.find(item => item.account.source === target)
    if (!destination) {
      if (target === "cloud" && cloudState === "guest") requestLogin("chat")
      if (target === "cloud" && cloudState === "offline") void refreshCloud()
      return
    }
    destination.chat.newChat(workspaceId, {
      keepDraft: target !== source || (workspaceId === null && chat.sessionId !== null)
        || (source !== "legacy" && (workspaceId !== chat.workspaceId || !!chat.sessionId))
        || (showWelcome && !!chat.workspaceId && !!workspaceId && workspaceId !== chat.workspaceId),
    })
    inputRef.current?.focus()
  }

  function returnHome() {
    chat.newChat(null, { keepDraft: true })
    inputRef.current?.focus()
  }

  /** 只追加到当前会话草稿，保留原有内容和附件，不触发发送。 */
  function appendDraft(text: string) {
    const input = inputRef.current
    if (!input || !text) return
    const draft = input.value
    chat.setDraft(draft ? draft + "\n\n" + text : text)
    requestAnimationFrame(() => {
      if (!input.isConnected) return
      input.focus()
      input.setSelectionRange(input.value.length, input.value.length)
      input.scrollTop = input.scrollHeight
    })
  }

  function quote(text: string) {
    const lines = text.replace(/\r\n?/g, "\n").replace(/\n$/, "").split("\n")
    appendDraft(lines.map(line => "> " + line).join("\n") + "\n\n")
  }

  function openSettings(tab: SettingsTab = "profile"): void {
    if (!settings) void navigate(`/settings/${tab}`, { state: { accountScope: scope, settingsFromAccount: scope } })
  }

  function returnToChat(): void {
    // 子页之间替换历史记录，确保返回原聊天。直接访问设置或换号后回首页。
    if (location.state?.settingsFromAccount === scope) void navigate(-1)
    else void navigate("/", { replace: true })
  }

  function projectCreated(id: string, target: Source) {
    if (showWelcome && target === source) chat.selectWorkspace(id)
    else startOver(id, target)
  }

  const lastTurn = chat.turns.at(-1)
  const tasks = [...chat.turns.flatMap(turn => turn.tasks ?? []), ...chat.unattachedTasks]
  const targetTask = location.state?.accountScope === scope ? location.state.taskId : undefined
  const readyTask = targetTask && tasks.some(task => task.id === targetTask)
  useEffect(() => {
    if (!readyTask) return
    showTask(targetTask)
    void navigate(location.pathname, { replace: true, state: { accountScope: scope } })
  }, [readyTask, targetTask, navigate, location.pathname, scope])
  const selected = tasks.find(t => t.id === selectedId)
  const actionTask = tasks.find(t => t.id === action?.id)
  const taskStates = tasks.map(task => task.id + task.state)
  const project = projects.items.find(item => item.id === chat.workspaceId)
  const defaultEnvironment = fixedLocation[source] ?? (environment.saving || environment.error ? undefined : environment.status?.environment)
  const activeEnvironment = chat.workspaceId ? project?.execution_environment : defaultEnvironment
  const fileRevision = [chat.sessionId, activeEnvironment, lastTurn?.id, lastTurn?.attempt, lastTurn?.status, ...taskStates].join("/")
  const shellProps = {
    workspaceId: !chat.sessionId || chat.verified ? chat.workspaceId : null, projects, composerRef: inputRef,
    defaultEnvironment,
    onCreated: projectCreated, fileRevision, history: chat.history, activeId: chat.sessionId, onHome: returnHome,
    onNew: startOver, onSettings: () => openSettings(),
  }

  if (settings) return (
    <ChatShell {...shellProps} onReturnToChat={returnToChat} traceButton={null} taskPanel={null}>
      {settings === "profile" ? <ProfilePage /> : settings === "execution"
        ? <ExecutionSettings {...environment} /> : <ModelSettings models={chat.models} />}
    </ChatShell>
  )

  if (chat.detailStatus === "missing") return <NotFound message="找不到这段聊天" />
  if (chat.detailStatus === "deleted") return <NotFound message="这段聊天已删除" />
  if (chat.correctPath) {
    const message = chat.correctPath.startsWith("/c/") ? "这段聊天是普通聊天"
      : workspaceId ? "链接中的项目 ID 与聊天不匹配" : "链接缺少聊天所属的项目 ID"
    return <NotFound message={message} correctPath={chat.correctPath} />
  }
  if (!chat.sessionId && chat.workspaceId && !projects.items.some(project => project.id === chat.workspaceId)) {
    if (projects.error) return <main className="auth-page"><div role="alert">暂时无法读取项目。 <button onClick={projects.load}>重试</button></div></main>
    if (!projects.loaded) return <main className="auth-page" role="status">正在读取项目…</main>
    return <NotFound message="找不到这个项目" />
  }

  return (
    <ChatShell {...shellProps}
      executionNotice={<ExecutionNotice preferences={environment} project={!!chat.workspaceId} newChat={showWelcome}
        environment={fixedLocation[source] ?? activeEnvironment} />}
      traceButton={chat.sessionId && chat.verified && <button type="button" className="rail-icon" ref={traceTrigger}
        aria-label="对话轨迹" title="对话轨迹" aria-expanded={traceSession === chat.sessionId}
        onClick={() => { setSelectedId(null); setTraceSession(traceSession === chat.sessionId ? null : chat.sessionId) }}><ListTree /></button>}
      taskPanel={(chat.sessionId ? chat.verified : source !== "legacy") &&
        <TaskPanel key={chat.sessionId} hasSession={!!chat.sessionId} trigger={taskTrigger} tasks={tasks} loaded={chat.tasksLoaded}
        onSelect={showTask} onAction={setAction} confirming={!!actionTask} />}>
      <ChatModelLabel value={chatLabel}>
      <main className={showWelcome ? "chat-main is-empty" : "chat-main"} aria-label="Moegal 对话">
        {hasMessages ? (
          <QuoteSelection value={quote}>
            <ChatThread sessionId={chat.sessionId} turns={chat.turns} provisionalTurnId={chat.provisionalTurnId}
              preview={chat.modelPreview} unattachedTasks={chat.unattachedTasks} onShowTask={showTask}
              onAppend={appendDraft} onTrace={chat.sessionId && chat.verified
                ? () => { setSelectedId(null); setTraceSession(chat.sessionId) } : undefined}
              onRetry={chat.retryTurn}
              canRetry={!!chat.selectedModel && !chat.busy && !chat.savingEffort && chat.detailStatus === "ready"} />
          </QuoteSelection>
        ) : showWelcome ? (
          <section className="welcome" aria-labelledby="welcome-title">
            <div className="welcome-inner">
              <Monogram size="hero" />
              <h1 id="welcome-title">今天想聊些什么？</h1>
            </div>
          </section>
        ) : <div className="thread-placeholder" role="status">
          {chat.detailStatus === "loading" ? "正在读取对话…" : null}
        </div>}
        <div className="composer-dock">
          {(readError || chat.error) && (
            <div className="chat-notice" role="alert">
              <MessageCircle aria-hidden="true" />
              <span>{readError ? "暂时无法读取这段对话。" : chat.error}</span>
              <button type="button" onClick={readError ? chat.reloadDetail : chat.send}>
                <RotateCcw />重试
              </button>
            </div>
          )}
          {chat.detailStatus === "ready" && (catalogError || emptyCatalog || missingModel) && (
            <div className="chat-notice" role="alert">
              <span>{catalogError || (emptyCatalog ? "当前没有可用的模型。" : "所选模型已不可用，请重新选择。")}</span>
              {(catalogError || emptyCatalog) && (
                <button type="button" onClick={refresh} disabled={loading}><RotateCcw />重新加载模型</button>
              )}
            </div>
          )}
          {chat.detailStatus === "ready" && allHidden && (
            <div className="chat-notice" role="alert">
              <span>已勾选的模型暂时都不可用，请调整模型设置。</span>
              <button type="button" onClick={() => openSettings("models")}>模型设置</button>
            </div>
          )}
          {chat.autoSwitched && chat.selectedModel && (
            <p className="compact-status" role="status">原模型已隐藏，已自动切换到 {chatLabel(chat.selectedModel)}。</p>
          )}
          {chat.invalidEffort && (
            <div className="chat-notice" role="status">
              <span>原思考强度已不可用，本次使用模型默认值。</span>
              <button type="button" disabled={chat.savingEffort} onClick={() => chat.selectEffort(null)}>清除偏好</button>
            </div>
          )}
          {chat.effortSaveFailed && <p className="chat-notice" role="alert">思考强度保存失败，请重新选择。</p>}
          {chat.storageUnavailable && <p className="storage-notice" role="status">此标签页暂时无法保存草稿和待发送消息。</p>}
          <MessageQueue key={chat.sessionId} messages={chat.queuedMessages} onCancel={chat.cancelQueued} inputRef={inputRef} />
          {chat.compactionStatus && <p className="compact-status" role="status">{{
            queued: "已安排压缩，将在下一条待发送消息前执行。", running: "正在压缩上下文…",
            unchanged: "当前没有可进一步压缩的历史。", failed: "上下文压缩失败，可用 /compact 重试。",
            completed: "上下文已压缩。",
          }[chat.compactionStatus]}</p>}
          <ChatComposer key={"composer-" + (chat.sessionId ?? (source === "legacy" ? "" : chat.workspaceId))}
            draft={chat.draft} attachments={chat.attachments} setAttachments={chat.setAttachments} busy={chat.busy} submitting={chat.submitting}
            canCompact={!!chat.sessionId && !chat.compactPending && chat.turns.some(t => t.status !== "failed")}
            onCompact={chat.compactContext}
            canStop={chat.compactPending || !!chat.hasLiveReply || !!chat.queuedMessages.length || tasks.some(isActiveTask)}
            stopping={chat.lastStop?.outcome === "stopping"} onStop={() => setStopDialog(chat.sessionId)}
            hasModel={!!chat.selectedModel && chat.detailStatus === "ready" && !chat.needsDeliveryRetry
              && !chat.savingEffort && !environment.saving}
            supportsImages={supportsImages(chat.selectedModel)} sessionId={chat.sessionId}
            workspaceId={chat.workspaceId} environment={activeEnvironment}
            inputRef={inputRef} onDraft={chat.setDraft} onSend={chat.send}
            contextUsage={chat.sessionId && <ContextUsageIndicator key={chat.sessionId} usage={chat.contextUsage}
              lastCompaction={chat.lastCompaction} selectedModelId={chat.selectedModel?.id} />}
          >
            <ModelSelector
              selected={chat.selectedModel} models={visibleModels} loading={loading}
              disabled={pickerDisabled} savingEffort={chat.savingEffort}
              effort={chat.effort} onSelectEffort={chat.selectEffort}
              onRefresh={refresh} onSelect={chat.selectModel}
            />
          </ChatComposer>
        </div>
      </main>
      </ChatModelLabel>
      {chat.sessionId && traceSession === chat.sessionId && <Trajectory key={chat.sessionId} sessionId={chat.sessionId}
        turns={chat.turns} onTask={showTask} onClose={() => { setTraceSession(null); traceTrigger.current?.focus() }} />}
      {stopDialog && stopDialog === chat.sessionId && <StopChatDialog input={inputRef} onStop={chat.stopChat}
        onClose={() => setStopDialog(null)} onResult={result => { setStopDialog(null); setStopResult(result) }} />}
      {receipt && receipt.outcome !== "stopping" && <StopToast key={receipt.id} outcome={receipt.outcome} onClose={dismissToast} />}
      {selected && chat.sessionId && <TaskSidebar task={selected} sessionId={chat.sessionId} sidebar={sidebar}
        onClose={closeSidebar} onStop={() => setAction({ kind: "stop", id: selected.id })} />}
      {action && actionTask && chat.sessionId && <TaskActionDialog key={action.id} action={action} task={actionTask}
        sessionId={chat.sessionId} trigger={taskTrigger} onClose={() => setAction(null)} onChanged={chat.reloadDetail} />}
    </ChatShell>
  )
}
