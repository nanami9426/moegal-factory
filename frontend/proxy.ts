export function apiProxy(target: string) {
  // Preserve the browser-facing host for the backend's same-origin write check.
  return Object.fromEntries(["/api", "/auth", "/chat", "/models", "/sessions", "/tasks", "/workspaces", "/uploads"]
    .map(path => [path, { target, changeOrigin: false }]))
}
