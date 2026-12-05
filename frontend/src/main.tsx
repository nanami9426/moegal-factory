import { lazy, StrictMode, Suspense } from "react"
import { createRoot } from "react-dom/client"

import { AuthGate } from "./auth/AuthGate"
import "./styles.css"

const ChatPage = lazy(() => import("@/chat/ChatPage").then(module => ({ default: module.ChatPage })))

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <AuthGate>
      <Suspense fallback={<main className="auth-page" role="status">正在加载聊天…</main>}>
        <ChatPage />
      </Suspense>
    </AuthGate>
  </StrictMode>,
)
