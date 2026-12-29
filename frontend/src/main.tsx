import { lazy, StrictMode, Suspense } from "react"
import { createRoot } from "react-dom/client"
import { BrowserRouter, Navigate, Outlet, Route, Routes, useLocation } from "react-router"
import { isTauri } from "@tauri-apps/api/core"
import { DesktopMenuHost } from "@/components/ui/context-menu"
import { NativeFileStatus } from "@/desktop/native-files"

import { AuthGate } from "./auth/AuthGate"
import { clearCopiedChatState } from "./chat/tab-state"
import { initDesktop } from "./desktop/runtime"
import { NotFound } from "./not-found"
import "./styles.css"

const ChatPage = lazy(() => import("@/chat/ChatPage").then(module => ({ default: module.ChatPage })))

// 兼容旧书签，只保留资源路径。旧前缀不再决定访问哪个服务。
function OldBookmark() {
  const { pathname, search, hash } = useLocation()
  const path = pathname.replace(/^\/(?:local|cloud)\/*/i, "/")
  return <Navigate replace to={{ pathname: path, search, hash }} />
}

initDesktop()
clearCopiedChatState()
createRoot(document.getElementById("root")!).render(
  <StrictMode>
    {isTauri() && <DesktopMenuHost />}
    {isTauri() && <NativeFileStatus />}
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
          <Route path="settings" element={<Navigate replace to="/settings/profile" />} />
          <Route path="settings/profile" element={<ChatPage settings="profile" />} />
          <Route path="settings/models" element={<ChatPage settings="models" />} />
          <Route path="settings/execution" element={<ChatPage settings="execution" />} />
        </Route>
        <Route path="local/*" element={<OldBookmark />} />
        <Route path="cloud/*" element={<OldBookmark />} />
        <Route path="*" element={<NotFound />} />
      </Routes>
    </BrowserRouter>
  </StrictMode>,
)
