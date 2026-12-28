// 这个文件只从随程序编译的状态页加载。服务端返回的文本一律用 textContent 展示。
const invoke = window.__TAURI__.core.invoke
const actions = document.querySelector("footer")
let revision = 0
let phase = "starting"

function button(label, action, style = "") {
  const element = document.createElement("button")
  element.textContent = label
  element.className = style
  element.onclick = () => invoke("desktop_action", { action })
  actions.appendChild(element)
}

window.refreshScreen = async () => {
  const version = ++revision
  const state = await invoke("desktop_state")
  if (version !== revision) return
  phase = state.phase
  document.querySelector("h1").textContent = state.title
  document.querySelector("#detail").textContent = state.detail
  document.querySelector(".activity").hidden = !["starting", "stopping"].includes(phase)
  actions.replaceChildren()
  if (phase === "confirm") {
    button("取消", "cancel")
    button("隐藏到托盘", "hide", "primary")
    button("停止并退出", "confirm", "confirm")
  } else if (phase === "failed") {
    button("查看日志", "logs", "quiet")
    button("退出", "quit")
    button("重试", "retry", state.attach ? "" : "primary")
    if (state.attach) button("连接现有服务", "attach", "primary")
  } else if (phase === "running") {
    button("查看日志", "logs", "quiet")
    button("退出鸽酱", "quit")
    button("打开工作台", "show", "primary")
  } else if (phase === "starting") {
    button("隐藏到托盘", "hide")
  }
}
window.addEventListener("keydown", event => {
  if (event.key === "Escape") void invoke("desktop_action", { action: "cancel" })
})
void window.refreshScreen()
