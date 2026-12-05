import { useRef } from "react"
import { MessageCircle, Plus, RotateCcw } from "lucide-react"

import { ChatComposer } from "@/chat/chat-composer"
import { ChatShell } from "@/chat/chat-shell"
import { ChatThread } from "@/chat/chat-thread"
import { TaskPanel, type TaskPanelHandle } from "@/chat/task-panel"
import { ModelSelector } from "@/models/model-selector"
import { Monogram } from "@/components/monogram"
import { useChat } from "@/chat/use-chat"
import { ProjectPicker } from "@/workspaces/projects"
import { useProjects } from "@/workspaces/use-projects"

export function ChatPage() {
  const projects = useProjects()
  const chat = useChat(projects)
  const inputRef = useRef<HTMLTextAreaElement>(null)
  const panelRef = useRef<TaskPanelHandle>(null)
  const hasMessages = chat.turns.length > 0
  const showWelcome = !hasMessages && !chat.sessionId
  const missing = chat.detailStatus === "missing"
  const readError = chat.detailStatus === "error"
  const { catalog, loading, error: catalogError, refresh } = chat.models
  const options = catalog?.models ?? []
  const emptyCatalog = catalog !== null && !options.length
  const missingModel = catalog !== null && !chat.selectedModel && !emptyCatalog

  function startOver(workspaceId: string | null) {
    chat.newChat(workspaceId, { keepDraft: workspaceId === null && chat.sessionId !== null })
    inputRef.current?.focus()
  }

  function returnHome() {
    chat.newChat(null, { keepDraft: true })
    inputRef.current?.focus()
  }

  function projectCreated(id: string) {
    if (showWelcome) chat.selectWorkspace(id)
    else chat.newChat(id)
  }

  const lastTurn = chat.turns.at(-1)
  const tasks = [...chat.turns.flatMap(turn => turn.tasks ?? []), ...chat.unattachedTasks]
  const taskStates = tasks.map(task => task.id + task.state)
  const fileRevision = [chat.sessionId, lastTurn?.id, lastTurn?.attempt, lastTurn?.status, ...taskStates].join("/")

  return (
    <ChatShell workspaceId={chat.workspaceId} projects={projects} composerRef={inputRef} onCreated={projectCreated}
      fileRevision={fileRevision} history={chat.history} activeId={chat.sessionId} onHome={returnHome} onNew={startOver}
      taskPanel={chat.sessionId && <TaskPanel key={chat.sessionId} ref={panelRef} sessionId={chat.sessionId} tasks={tasks} loaded={chat.tasksLoaded} />}
      onSelect={chat.openSession} onDelete={chat.deleteSession}>
      <main className={showWelcome ? "chat-main is-empty" : "chat-main"} aria-label="Moegal 对话">
        {hasMessages ? (
          <ChatThread sessionId={chat.sessionId} turns={chat.turns} tasks={tasks} onShowTask={id => panelRef.current?.showTask(id)}
            onRetry={chat.retryTurn}
            canRetry={!!chat.selectedModel && !chat.busy && chat.detailStatus === "ready"} />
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
          {(missing || readError || chat.error) && (
            <div className="chat-notice" role="alert">
              <MessageCircle aria-hidden="true" />
              <span>{missing ? "这段会话已不存在，请开始新对话。" : readError ? "暂时无法读取这段对话。" : chat.error}</span>
              <button type="button" onClick={missing ? () => startOver(chat.workspaceId) : readError ? chat.reloadDetail : chat.send}>
                {missing ? <Plus /> : <RotateCcw />}{missing ? "新对话" : "重试"}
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
          {chat.storageUnavailable && <p className="storage-notice" role="status">此标签页暂时无法记住草稿和当前会话。</p>}
          <ChatComposer
            draft={chat.draft} busy={chat.busy} expired={missing}
            hasModel={!!chat.selectedModel && chat.detailStatus === "ready"} inputRef={inputRef} onDraft={chat.setDraft} onSend={chat.send}
          >
            {showWelcome && <ProjectPicker projects={projects} selected={chat.workspaceId} onSelect={chat.selectWorkspace} />}
            <ModelSelector
              selected={chat.selectedModel} options={options} loading={loading} disabled={chat.busy || chat.detailStatus !== "ready"}
              onRefresh={refresh} onSelect={chat.selectModel}
            />
          </ChatComposer>
        </div>
      </main>
    </ChatShell>
  )
}
