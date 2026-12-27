export function chatPath(workspaceId: string | null, sessionId: string | null) {
  const project = workspaceId ? "/g/" + encodeURIComponent(workspaceId) : ""
  return sessionId ? project + "/c/" + encodeURIComponent(sessionId) : project || "/"
}
