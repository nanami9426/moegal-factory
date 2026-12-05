export function chatPath(workspaceId: string | null, sessionId: string | null = null) {
  const project = workspaceId ? "/g/" + encodeURIComponent(workspaceId) : ""
  if (sessionId) return project + "/c/" + encodeURIComponent(sessionId)
  return project || "/"
}
