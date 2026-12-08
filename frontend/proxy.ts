export function apiProxy(target: string) {
  // Preserve the browser-facing host for the backend's same-origin write check.
  return Object.fromEntries(["/auth", "/chat", "/models", "/sessions", "/workspaces", "/uploads"].map(path => [path, { target, changeOrigin: false }]))
}
