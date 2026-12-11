import { lazy, StrictMode, Suspense } from "react"
import { createRoot } from "react-dom/client"
import { BrowserRouter, Outlet, Route, Routes } from "react-router"

import { AuthGate } from "./auth/AuthGate"
import { clearCopiedChatState } from "./chat/tab-state"
import { NotFound } from "./not-found"
import "./styles.css"

const ChatPage = lazy(() => import("@/chat/ChatPage").then(module => ({ default: module.ChatPage })))

clearCopiedChatState()
createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <BrowserRouter useTransitions={false}>
      <Routes>
        <Route element={<AuthGate>
          <Suspense fallback={<main className="auth-page" role="status">正在加载页面…</main>}><Outlet /></Suspense>
        </AuthGate>}>
          <Route index element={<ChatPage />} />
          <Route path="c/:sessionId" element={<ChatPage />} />
          <Route path="g/:workspaceId" element={<ChatPage />} />
          <Route path="g/:workspaceId/c/:sessionId" element={<ChatPage />} />
          <Route path="profile" element={<ChatPage profile />} />
        </Route>
        <Route path="*" element={<NotFound />} />
      </Routes>
    </BrowserRouter>
  </StrictMode>,
)
