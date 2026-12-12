import { useEffect, useLayoutEffect, useRef, useState } from "react"
import type { KeyboardEvent, PointerEvent, ReactElement, RefObject } from "react"
import { Dialog } from "@base-ui/react/dialog"
import { Camera, ZoomIn, ZoomOut } from "lucide-react"
import { useAccount } from "./session"
import { UserAvatar } from "./user-avatar"

const outputSize = 256
const maxFileBytes = 10 * 1024 * 1024

async function readAvatar(file: File): Promise<ImageBitmap> {
  if (file.size > maxFileBytes) throw new Error("请选择不超过 10 MiB 的图片。")
  // 文件选择器的格式过滤只是提示，检查文件头后再交给浏览器解码。
  const bytes = new Uint8Array(await file.slice(0, 12).arrayBuffer())
  const header = String.fromCharCode(...bytes)
  const png = header.startsWith("\x89PNG\r\n\x1a\n")
  const jpeg = header.startsWith("\xff\xd8\xff")
  const webp = header.startsWith("RIFF") && header.slice(8) === "WEBP"
  if (!png && !jpeg && !webp) throw new Error("请选择 JPG、PNG 或 WebP 图片。")
  try {
    return await createImageBitmap(file)
  } catch {
    throw new Error("无法读取这张图片，请换一张重试。")
  }
}

export function AvatarEditor(): ReactElement {
  const { user } = useAccount()
  const input = useRef<HTMLInputElement>(null)
  const changeButton = useRef<HTMLButtonElement>(null)
  const [file, setFile] = useState<File | null>(null)
  const [image, setImage] = useState<ImageBitmap | null>(null)
  const [reset, setReset] = useState(false)
  const [error, setError] = useState("")

  useEffect(() => {
    if (!file) return
    let disposed = false
    let bitmap: ImageBitmap | undefined
    void readAvatar(file).then(result => {
      if (disposed) { result.close(); return }
      bitmap = result
      setImage(result)
    }).catch((reason: Error) => {
      if (!disposed) { setError(reason.message); setFile(null) }
    })
    return () => { disposed = true; bitmap?.close() }
  }, [file])

  function close(): void {
    setFile(null)
    setImage(null)
    setReset(false)
  }

  const loading = !!file && !image
  return <>
    <input hidden type="file" ref={input} accept="image/jpeg,image/png,image/webp"
      aria-label="选择头像图片" onChange={event => {
        const selected = event.currentTarget.files?.[0]
        event.currentTarget.value = ""
        if (selected) { setError(""); setFile(selected) }
      }} />
    <div className="avatar-controls">
      <button type="button" className="avatar-picture" aria-label="选择新头像" disabled={loading}
        onClick={() => input.current?.click()}>
        <UserAvatar className="profile-avatar" size={60} alt="用户头像" />
      </button>
      <div className="avatar-actions">
        <button type="button" className="avatar-change" ref={changeButton} disabled={loading}
          onClick={() => input.current?.click()}>
          <Camera aria-hidden="true" />{loading ? "读取中…" : "更换头像"}
        </button>
        {user.avatar_version && <button type="button" className="avatar-reset" disabled={loading}
          onClick={() => { setError(""); setReset(true) }}>恢复默认</button>}
      </div>
    </div>
    {error && <p role="alert" className="avatar-error">{error}</p>}
    {(image || reset) && <AvatarDialog image={image} onClose={close} returnFocus={changeButton} />}
  </>
}

interface Crop {
  x: number
  y: number
  zoom: number
}

/** 用原图像素表示裁剪中心，将取景框约束在图像内，避免拖动或缩小时出现空边。 */
function constrain(image: ImageBitmap, crop: Crop): Crop {
  const radius = Math.min(image.width, image.height) / (2 * crop.zoom)
  return {
    x: Math.max(radius, Math.min(image.width - radius, crop.x)),
    y: Math.max(radius, Math.min(image.height - radius, crop.y)),
    zoom: crop.zoom,
  }
}

interface AvatarDialogProps {
  image: ImageBitmap | null
  onClose: () => void
  returnFocus: RefObject<HTMLButtonElement | null>
}

/**
 * 预览并保存头像。预览和导出使用同一画布，圆形遮罩只影响显示。
 *
 * @param props.image 已解码的原图，传入 null 时确认恢复默认头像。
 * @param props.onClose 关闭对话框并释放选中的图片。
 * @param props.returnFocus 关闭后接收键盘焦点的按钮。
 */
function AvatarDialog({ image, onClose, returnFocus }: AvatarDialogProps): ReactElement {
  const { updateAvatar } = useAccount()
  // 弹窗通过 Portal 延后挂载，等画布实际出现后再绘制第一帧。
  const [canvas, setCanvas] = useState<HTMLCanvasElement | null>(null)
  const drag = useRef<{ id: number; x: number; y: number } | null>(null)
  const [crop, setCrop] = useState<Crop>({ x: (image?.width ?? 0) / 2, y: (image?.height ?? 0) / 2, zoom: 1 })
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const side = image ? Math.min(image.width, image.height) / crop.zoom : 0

  useLayoutEffect(() => {
    if (!image || !canvas) return
    const context = canvas.getContext("2d")
    if (!context) { setError("无法预览图片，请换一个浏览器重试。"); return }
    context.clearRect(0, 0, outputSize, outputSize)
    context.imageSmoothingQuality = "high"
    context.drawImage(image, crop.x - side / 2, crop.y - side / 2, side, side, 0, 0, outputSize, outputSize)
  }, [canvas, image, crop, side])

  function move(dx: number, dy: number): void {
    if (!image || busy) return
    setCrop(previous => constrain(image, { ...previous, x: previous.x - dx, y: previous.y - dy }))
  }

  function pan(event: PointerEvent<HTMLCanvasElement>): void {
    const start = drag.current
    if (!start || start.id !== event.pointerId) return
    const ratio = side / event.currentTarget.getBoundingClientRect().width
    move((event.clientX - start.x) * ratio, (event.clientY - start.y) * ratio)
    start.x = event.clientX
    start.y = event.clientY
  }

  function nudge(event: KeyboardEvent<HTMLCanvasElement>): void {
    const step = side / (event.shiftKey ? 10 : 50)
    switch (event.key) {
      case "ArrowLeft": move(-step, 0); break
      case "ArrowRight": move(step, 0); break
      case "ArrowUp": move(0, -step); break
      case "ArrowDown": move(0, step); break
      default: return
    }
    event.preventDefault()
  }

  async function save(): Promise<void> {
    if (busy) return
    setBusy(true)
    setError("")
    try {
      let png: Blob | null = null
      if (image) {
        if (!canvas?.getContext("2d")) throw new Error()
        png = await new Promise<Blob | null>(resolve => canvas.toBlob(resolve, "image/png"))
        if (!png) throw new Error()
      }
      await updateAvatar(png)
      onClose()
    } catch {
      setError(image ? "头像保存失败，请重试。" : "恢复默认头像失败，请重试。")
      setBusy(false)
    }
  }

  return <Dialog.Root open onOpenChange={open => { if (!open && !busy) onClose() }}>
    <Dialog.Portal>
      <Dialog.Backdrop className="modal-backdrop" forceRender />
      <Dialog.Popup className="modal-card avatar-dialog" finalFocus={returnFocus}>
        <Dialog.Title>{image ? "裁剪头像" : "恢复默认头像？"}</Dialog.Title>
        <Dialog.Description>{image
          ? "拖动图片或用方向键调整位置，用下方滑块缩放。"
          : "当前自定义头像将被删除，所有设备都会显示默认头像。"}</Dialog.Description>
        {image && <>
          <canvas className="avatar-crop" ref={setCanvas} width={outputSize} height={outputSize}
            role="img" aria-label="头像裁剪预览" tabIndex={0} onKeyDown={nudge}
            onPointerDown={event => {
              if (busy || !event.isPrimary || event.button !== 0) return
              event.currentTarget.setPointerCapture(event.pointerId)
              drag.current = { id: event.pointerId, x: event.clientX, y: event.clientY }
            }}
            onPointerMove={pan}
            onLostPointerCapture={() => { drag.current = null }} />
          <label className="avatar-zoom">
            <ZoomOut aria-hidden="true" />
            <input type="range" aria-label="缩放头像" min="1" max="4" step="0.01" value={crop.zoom} disabled={busy}
              aria-valuetext={Math.round(crop.zoom * 100) + "%"}
              onChange={event => setCrop(constrain(image, { ...crop, zoom: event.currentTarget.valueAsNumber }))} />
            <ZoomIn aria-hidden="true" />
          </label>
        </>}
        {error && <p role="alert">{error}</p>}
        <div className="modal-actions">
          <button type="button" onClick={onClose} disabled={busy}>取消</button>
          <button type="button" className="avatar-save" onClick={save} disabled={busy || (!!image && !canvas)}>
            {busy ? "保存中…" : image ? "保存" : "恢复默认"}
          </button>
        </div>
      </Dialog.Popup>
    </Dialog.Portal>
  </Dialog.Root>
}
