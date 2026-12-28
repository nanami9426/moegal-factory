import { isTauri } from "@tauri-apps/api/core"

/** 保持工作台的浏览器行为，桌面外链由原生窗口的新窗口处理器交给系统浏览器。 */
export function initDesktop(): void {
  if (!isTauri()) return
  document.title = "鸽酱"
  document.addEventListener("click", event => {
    const link = event.target instanceof Element ? event.target.closest("a") : null
    if (!link || link.hasAttribute("download") || link.origin === location.origin) return
    if (link.protocol === "http:" || link.protocol === "https:") {
      link.target = "_blank"
      link.rel = "noopener noreferrer"
    } else {
      event.preventDefault()
    }
  }, true)
}
