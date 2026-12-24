import { lazy, StrictMode, Suspense } from "react"
import { createRoot } from "react-dom/client"
import { BrowserRouter, Navigate, Outlet, Route, Routes } from "react-router"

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
          <Route path="profile" element={<Navigate replace to="/settings/profile" />} />
          {/* 与聊天保持相同的组件层级，进入设置时不卸载待确认提交和侧栏。 */}
          <Route path="settings" element={<Navigate replace to="/settings/profile" />} />
          <Route path="settings/profile" element={<ChatPage settings="profile" />} />
          <Route path="settings/models" element={<ChatPage settings="models" />} />
          <Route path="settings/execution" element={<ChatPage settings="execution" />} />
        </Route>
        <Route path="*" element={<NotFound />} />
      </Routes>
    </BrowserRouter>
  </StrictMode>,
)
