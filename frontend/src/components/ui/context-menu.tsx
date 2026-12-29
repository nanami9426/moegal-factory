import {
  cloneElement, createContext, Fragment, useContext, useEffect, useRef, useState,
  type MouseEvent, type ReactElement,
} from "react"
import { ContextMenu } from "@base-ui/react/context-menu"
import { isTauri } from "@tauri-apps/api/core"
import { Copy, Download, TextQuote, type LucideIcon } from "lucide-react"
import "./context-menu.css"

export interface MenuAction {
  label: string
  icon?: LucideIcon
  run: () => void
  danger?: boolean
  disabled?: boolean
  separatorBefore?: boolean
}

export const QuoteSelection = createContext<((text: string) => void) | null>(null)

export function copyAction(label: string, text: string | (() => string)): MenuAction {
  return {
    label, icon: Copy,
    async run() {
      let message = "已复制"
      try {
        await navigator.clipboard.writeText(typeof text === "function" ? text() : text)
      } catch {
        message = "复制失败，请重试"
      }
      window.dispatchEvent(new CustomEvent("moegal:copy-feedback", { detail: message }))
    },
  }
}

export function downloadAction(href: string, filename: string, label = "下载"): MenuAction {
  return {
    label, icon: Download,
    run() {
      const link = document.createElement("a")
      link.href = href
      link.download = filename
      link.click()
    },
  }
}

function editable(target: EventTarget | null): boolean {
  return target instanceof Element && (!!target.closest("input,textarea,select")
    || (target instanceof HTMLElement && target.isContentEditable))
}

/** 菜单聚焦前记录文字，只处理鼠标命中的选区，不取其他面板留下的选区。 */
function selectedText(event: globalThis.MouseEvent): string {
  const selection = window.getSelection()
  if (!selection?.rangeCount || selection.isCollapsed) return ""
  const range = selection.getRangeAt(0)
  if (!(event.target instanceof Node) || !range.intersectsNode(event.target)) return ""
  const inside = Array.from(range.getClientRects()).some(rect =>
    event.clientX >= rect.left && event.clientX <= rect.right &&
    event.clientY >= rect.top && event.clientY <= rect.bottom)
  return inside ? selection.toString() : ""
}

function anchorAt(event: globalThis.MouseEvent) {
  const { clientX: x, clientY: y } = event
  return {
    getBoundingClientRect: () => new DOMRect(x, y, 0, 0),
    selection: selectedText(event),
  }
}

interface PopupProps {
  label: string
  items: readonly MenuAction[]
  anchor: ReturnType<typeof anchorAt>
  close: () => void
}

/** 只为当前右键目标挂载 Base UI 弹层，列表中的每行不各自注册全局事件。 */
function Popup({ label, items, anchor, close }: PopupProps) {
  const quote = useContext(QuoteSelection)
  const popup = useRef<HTMLDivElement>(null)
  const actions = anchor.selection ? [
    copyAction("复制", anchor.selection),
    ...(quote ? [{ label: "引用到输入框", icon: TextQuote, run: () => quote(anchor.selection) }] : []),
  ] : items
  useEffect(() => {
    // 包括两次连续右键。切换对象时不让上一个菜单挡住下一次点击。
    function outside(event: Event) {
      if (!popup.current?.contains(event.target as Node)) close()
    }
    // Esc 一次只退出最上层菜单，不能同时关掉文件面板、轨迹或图片预览。
    function escape(event: KeyboardEvent) {
      if (event.key !== "Escape") return
      event.preventDefault()
      event.stopPropagation()
      close()
    }
    document.addEventListener("pointerdown", outside, true)
    window.addEventListener("blur", close)
    window.addEventListener("keydown", escape, true)
    return () => {
      document.removeEventListener("pointerdown", outside, true)
      window.removeEventListener("blur", close)
      window.removeEventListener("keydown", escape, true)
    }
  }, [close])
  if (!actions.length) return null
  return (
    <ContextMenu.Root defaultOpen onOpenChange={open => { if (!open) close() }}>
      <ContextMenu.Portal>
        <ContextMenu.Positioner anchor={anchor} className="desktop-menu-positioner" collisionPadding={6}>
          <ContextMenu.Popup ref={popup} className="desktop-menu" aria-label={anchor.selection ? "所选文字" : label}
            finalFocus={false} onClick={event => event.stopPropagation()}>
            {actions.map(({ label, icon: Icon, disabled, run, danger, separatorBefore }, index) => (
              <Fragment key={label}>
                {!!index && separatorBefore && <ContextMenu.Separator className="desktop-menu-divider" />}
                <ContextMenu.Item disabled={disabled} data-danger={danger || undefined}
                  className="desktop-menu-item" onClick={() => { close(); run() }}>
                  {Icon && <Icon size={16} aria-hidden="true" />}{label}
                </ContextMenu.Item>
              </Fragment>
            ))}
          </ContextMenu.Popup>
        </ContextMenu.Positioner>
      </ContextMenu.Portal>
    </ContextMenu.Root>
  )
}

interface MenuProps {
  label: string
  items: readonly MenuAction[]
  children: ReactElement<{ onContextMenu?: (event: MouseEvent<HTMLElement>) => void }>
}

/**
 * 复用原有 DOM 元素和布局，菜单跟随所属行卸载，避免切换账号后执行旧操作。
 * @param label 菜单的无障碍名称。
 * @param items 按当前对象和权限计算的操作。
 * @param children 能传递 onContextMenu 的单个元素。
 */
export function DesktopMenu({ label, items, children }: MenuProps) {
  const [anchor, setAnchor] = useState<ReturnType<typeof anchorAt> | null>(null)
  if (!isTauri()) return children
  return <>
    {cloneElement(children, {
      onContextMenu(event) {
        children.props.onContextMenu?.(event)
        // 预览弹窗通过 Portal 渲染，React 仍会将其事件冒泡给下方的文件行。
        if (event.defaultPrevented || !event.currentTarget.contains(event.target as Node) || editable(event.target)) return
        event.stopPropagation()
        event.preventDefault()
        const point = anchorAt(event.nativeEvent)
        if (items.length || point.selection) setAnchor(point)
      },
    })}
    {anchor && <Popup label={label} anchor={anchor} items={items} close={() => setAnchor(null)} />}
  </>
}

/** 默认拦截页面菜单，编辑控件继续使用 WebView2 的输入法和剪贴板操作。 */
export function DesktopMenuHost() {
  const [anchor, setAnchor] = useState<ReturnType<typeof anchorAt> | null>(null)
  const [message, setMessage] = useState("")
  useEffect(() => {
    let timer = 0
    function menu(event: globalThis.MouseEvent) {
      if (editable(event.target) || event.defaultPrevented) return
      event.preventDefault()
      const point = anchorAt(event)
      if (point.selection) setAnchor(point)
    }
    function feedback(event: Event) {
      setMessage((event as CustomEvent<string>).detail)
      window.clearTimeout(timer)
      timer = window.setTimeout(() => setMessage(""), 1600)
    }
    document.addEventListener("contextmenu", menu)
    window.addEventListener("moegal:copy-feedback", feedback)
    return () => {
      document.removeEventListener("contextmenu", menu)
      window.removeEventListener("moegal:copy-feedback", feedback)
      window.clearTimeout(timer)
    }
  }, [])
  return <>
    {anchor && <Popup label="所选文字" items={[]} anchor={anchor} close={() => setAnchor(null)} />}
    {message && <div role="status" className="toast-notice desktop-menu-feedback"><span>{message}</span></div>}
  </>
}
