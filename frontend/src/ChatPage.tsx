import { useRef } from "react"
import { BookOpen, Feather, Lightbulb, MessageCircle, Plus, RotateCcw } from "lucide-react"

import { ChatComposer } from "@/components/chat-composer"
import { ChatShell } from "@/components/chat-shell"
import { ChatThread } from "@/components/chat-thread"
import { ModelSelector } from "@/components/model-selector"
import { Monogram } from "@/components/monogram"
import { useChat } from "@/use-chat"

const starters = [
  { title: "构思角色", prompt: "帮我设计一位有反差感的主角。", icon: Feather },
  { title: "打磨对白", prompt: "写一段陌生人初次见面的对白。", icon: BookOpen },
  { title: "寻找灵感", prompt: "给我三个意想不到的故事开头。", icon: Lightbulb },
]

export function ChatPage() {
  const chat = useChat()
  const inputRef = useRef<HTMLTextAreaElement>(null)
  const hasMessages = chat.turns.length > 0 || chat.pending !== null
  const showWelcome = !hasMessages && !chat.sessionId
  const missing = chat.detailStatus === "missing"
  const readError = chat.detailStatus === "error"
  const { catalog, loading, error: catalogError, refresh } = chat.models
  const options = catalog?.models ?? []
  const emptyCatalog = catalog !== null && !options.length
  const missingModel = catalog !== null && !chat.selectedModel && !emptyCatalog

  function startOver() {
    chat.newChat()
    inputRef.current?.focus()
  }

  return (
    <ChatShell history={chat.history} activeId={chat.sessionId} onNew={startOver} onSelect={chat.openSession}>
      <main className={showWelcome ? "chat-main is-empty" : "chat-main"} aria-label="Moegal 对话">
        {hasMessages ? (
          <ChatThread turns={chat.turns} pending={chat.pending} />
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
          {showWelcome && (
            <div className="starter-list" role="group" aria-label="对话灵感">
              {starters.map(({ title, prompt, icon: Icon }) => (
                <button key={title} className="starter" type="button" title={prompt} onClick={() => {
                  chat.setDraft(prompt)
                  inputRef.current?.focus()
                }}><Icon aria-hidden="true" />{title}</button>
              ))}
            </div>
          )}
          {(missing || readError || chat.error) && (
            <div className="chat-notice" role="alert">
              <MessageCircle aria-hidden="true" />
              <span>{missing ? "这段会话已不存在，请开始新对话。" : readError ? "暂时无法读取这段对话。" : chat.error}</span>
              <button type="button" onClick={missing ? startOver : readError ? chat.reloadDetail : chat.send}>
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
            draft={chat.draft} busy={!!chat.pending} expired={missing}
            hasModel={!!chat.selectedModel && chat.detailStatus === "ready"} inputRef={inputRef} onDraft={chat.setDraft} onSend={chat.send}
          >
            <ModelSelector
              selected={chat.selectedModel} options={options} loading={loading} disabled={!!chat.pending || chat.detailStatus !== "ready"}
              onRefresh={refresh} onSelect={chat.selectModel}
            />
          </ChatComposer>
        </div>
      </main>
    </ChatShell>
  )
}
