import { StrictMode } from "react"
import { createRoot } from "react-dom/client"

import { AuthGate } from "./auth/AuthGate"
import { ChatPage } from "@/chat/ChatPage"
import "./styles.css"

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <AuthGate><ChatPage /></AuthGate>
  </StrictMode>,
)
