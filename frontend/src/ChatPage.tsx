import { useRef } from "react"
import { BookOpen, Feather, Lightbulb, MessageCircle, Plus, RotateCcw } from "lucide-react"

import { ChatComposer } from "@/components/chat-composer"
import { ChatThread } from "@/components/chat-thread"
import { ModelSelector } from "@/components/model-selector"
import { Monogram } from "@/components/monogram"
import { Button } from "@/components/ui/button"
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
  const { catalog, loading, error: catalogError, refresh } = chat.models
  const options = catalog?.models ?? []
  const emptyCatalog = catalog !== null && !options.length
  const missingModel = catalog !== null && !chat.selectedModel && !emptyCatalog

  function startOver() {
    chat.newChat()
    inputRef.current?.focus()
  }

  return (
    <div className="chat-page">
      <header className="masthead">
        <div className="brand" aria-label="Moegal"><Monogram size="brand" /><span>Moegal</span></div>
        <Button variant="outline" className="new-chat" onClick={startOver}><Plus />新对话</Button>
      </header>
      <main className={hasMessages ? "chat-main" : "chat-main is-empty"} aria-label="Moegal 对话">
        {hasMessages ? (
          <ChatThread turns={chat.turns} pending={chat.pending} />
        ) : (
          <section className="welcome" aria-labelledby="welcome-title">
            <div className="welcome-inner">
              <Monogram size="hero" />
              <h1 id="welcome-title">今天想聊些什么？</h1>
            </div>
          </section>
        )}
        <div className="composer-dock">
          {!hasMessages && (
            <div className="starter-list" role="group" aria-label="对话灵感">
              {starters.map(({ title, prompt, icon: Icon }) => (
                <button key={title} className="starter" type="button" title={prompt} onClick={() => {
                  chat.setDraft(prompt)
                  inputRef.current?.focus()
                }}><Icon aria-hidden="true" />{title}</button>
              ))}
            </div>
          )}
          {(chat.expired || chat.error) && (
            <div className="chat-notice" role="alert">
              <MessageCircle aria-hidden="true" />
              <span>{chat.expired ? "这段会话已过期，记录仍可查看。请开始新对话。" : chat.error}</span>
              <button type="button" onClick={chat.expired ? startOver : chat.send}>
                {chat.expired ? <Plus /> : <RotateCcw />}{chat.expired ? "新对话" : "重试"}
              </button>
            </div>
          )}
          {!chat.expired && (catalogError || emptyCatalog || missingModel) && (
            <div className="chat-notice" role="alert">
              <span>{catalogError || (emptyCatalog ? "当前没有可用的模型。" : "所选模型已不可用，请重新选择。")}</span>
              {(catalogError || emptyCatalog) && (
                <button type="button" onClick={refresh} disabled={loading}><RotateCcw />重新加载模型</button>
              )}
            </div>
          )}
          {chat.storageUnavailable && <p className="storage-notice" role="status">此标签页暂时无法保存对话。</p>}
          <ChatComposer
            draft={chat.draft} busy={!!chat.pending} expired={chat.expired}
            hasModel={!!chat.selectedModel} inputRef={inputRef} onDraft={chat.setDraft} onSend={chat.send}
          >
            <ModelSelector
              selected={chat.selectedModel} options={options} loading={loading} disabled={!!chat.pending || chat.expired}
              onRefresh={refresh} onSelect={chat.selectModel}
            />
          </ChatComposer>
        </div>
      </main>
    </div>
  )
}
