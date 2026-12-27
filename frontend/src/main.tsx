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
          {/* 相同组件层级让跨来源切换和进入设置时保留两套独立的待发队列。 */}
          {["", "local", "cloud"].map(source => {
            const prefix = source ? source + "/" : ""
            return <Route key={source}>
              <Route path={source || "/"} element={<ChatPage />} />
              <Route path={prefix + "c/:sessionId"} element={<ChatPage />} />
              <Route path={prefix + "g/:workspaceId"} element={<ChatPage />} />
              <Route path={prefix + "g/:workspaceId/c/:sessionId"} element={<ChatPage />} />
              {["profile", "settings"].map(path =>
                <Route key={path} path={prefix + path} element={<Navigate replace to={"/" + prefix + "settings/profile"} />} />)}
              <Route path={prefix + "settings/profile"} element={<ChatPage settings="profile" />} />
              <Route path={prefix + "settings/models"} element={<ChatPage settings="models" />} />
              <Route path={prefix + "settings/execution"} element={<ChatPage settings="execution" />} />
            </Route>
          })}
        </Route>
        <Route path="*" element={<NotFound />} />
      </Routes>
    </BrowserRouter>
  </StrictMode>,
)
