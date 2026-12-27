import { pagePath, type Source } from "@/api/client"

export function chatPath(workspaceId: string | null, sessionId: string | null, source: Source) {
  const project = workspaceId ? "/g/" + encodeURIComponent(workspaceId) : ""
  return pagePath(source, sessionId ? project + "/c/" + encodeURIComponent(sessionId) : project || "/")
}
