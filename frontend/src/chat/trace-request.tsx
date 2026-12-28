import { useEffect, useRef, useState } from "react"
import { useAccount } from "@/auth/session"
import { fileSize, ImageThumbnail } from "@/workspaces/uploads"

interface WireImage {
  message: number
  part: number
  media_type: string
  width?: number
  height?: number
  bytes?: number
  encoded_bytes: number
  sha256?: string
  source_id?: string
  call_id?: string
  state: "available" | "deleted" | "unknown"
}

interface ImageSource {
  source_id: string
  turn_id?: string | null
  call_id?: string | null
}

interface ImageBudget {
  sent_count: number
  count_limit: number
  sent_bytes: number
  byte_limit: number
  new_count: number
  reasons: string[]
  sent?: ImageSource[]
  items: (ImageSource & {
    state: "offloaded" | "unsent" | "deleted" | "unsupported"
    new: boolean
    temporary: boolean
    reasons?: string[]
  })[]
}

const budgetReasons: Record<string, string> = { count: "数量超限", bytes: "体积超限", provider: "上游图片限制" }
const imageStates = {
  offloaded: "此前已卸载", unsent: "超限未送达", deleted: "已删除或不可读取", unsupported: "模型不支持视觉",
}

function ImageOrigin({ item }: { item: ImageSource }) {
  return <> · {item.call_id ? "工具返回" : "用户附件"}
    <small>来源 ID {item.source_id}</small>
    {item.turn_id && <small>轮次 {item.turn_id}</small>}
    {item.call_id && <small>调用 ID {item.call_id}</small>}
  </>
}

function ImageBudgetDetails({ budget }: { budget: ImageBudget }) {
  const unloaded = budget.items.filter(item => item.new && item.state === "offloaded").length
  return <details className="trace-budget">
    <summary>图片预算 · {budget.sent_count} / {budget.count_limit} 张 · {fileSize(budget.sent_bytes)}
      {unloaded > 0 && ` · 本次卸载 ${unloaded} 张`}</summary>
    <p>编码前体积 {fileSize(budget.sent_bytes)} / {fileSize(budget.byte_limit)} · 文字占位 {budget.items.length} 处</p>
    {budget.reasons.length > 0 && <p>{budget.reasons.map(reason => budgetReasons[reason] ?? reason).join("、")}</p>}
    <ol>
      {budget.items.map((item, index) => <li key={index}>
        <strong>{item.new && item.state === "offloaded" ? "本次卸载" : imageStates[item.state]}</strong>
        {item.temporary && " · 仅本次"}
        {!item.new && item.reasons?.map(reason => <span key={reason}> · {budgetReasons[reason] ?? reason}</span>)}
        <ImageOrigin item={item} />
      </li>)}
      {budget.sent?.map((item, index) => <li key={`sent-${index}`}>
        <strong>本次选用</strong><ImageOrigin item={item} />
      </li>)}
    </ol>
  </details>
}

type Content = string | { type?: string; text?: string; image_url?: unknown }[]

interface Message {
  type?: string
  role?: string
  name?: string
  content?: Content
  output?: Content
  arguments?: string
  call_id?: string
  tool_calls?: unknown[]
  tool_call_id?: string
}

export interface ModelNavigation { id: string; tab: "输入" | "输出" }

export function Payload({ label, value, open = false }: { label: string; value: unknown; open?: boolean }) {
  if (value == null) return null
  return <details className="trace-payload" open={open || undefined}>
    <summary>{label}</summary><pre>{typeof value === "string" ? value : JSON.stringify(value, null, 2)}</pre>
  </details>
}

function RequestJSON({ endpoint, summary, available, redacted }: {
  endpoint: string; summary: unknown; available: boolean; redacted: boolean
}) {
  const { request, api } = useAccount()
  const [expanded, setExpanded] = useState(false)
  const [text, setText] = useState("")
  const [error, setError] = useState("")
  useEffect(() => {
    if (!expanded || !available) { setText(""); return }
    const controller = new AbortController()
    setText(""); setError("")
    async function load() {
      const response = await request(endpoint, { signal: controller.signal, cache: "no-store" })
      if (!response.ok) throw new Error()
      const json = await response.json()
      if (!controller.signal.aborted) setText(JSON.stringify(json, null, 2))
    }
    void load().catch(() => { if (!controller.signal.aborted) setError("完整请求暂不可用。") })
    return () => controller.abort()
  }, [available, endpoint, expanded, request])
  return <>
    {available && <div className="trace-actions">
      <button type="button" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
        {expanded ? "收起完整 JSON" : "展开完整 JSON（含图片数据）"}
      </button>
      <a href={api.link(endpoint)} download="model-request.json">下载请求 JSON</a>
    </div>}
    {redacted && <p>请求中的敏感字段已脱敏。</p>}
    {expanded && available
      ? <div className="trace-payload">{text ? <pre>{text}</pre> : <p role="status">{error || "正在读取请求…"}</p>}</div>
      : <Payload label="请求摘要 JSON" value={summary} open />}
  </>
}

const roles: Record<string, string> = { system: "系统", developer: "开发者", user: "用户", assistant: "助手", tool: "工具" }

function ImageBlock({ image, url, endpoint, slot }: { image?: WireImage; url: unknown; endpoint: string; slot: number }) {
  const [visible, setVisible] = useState(false)
  if (!image) {
    if (typeof url === "string") return <p>图片 URL <code>{url}</code></p>
    const legacy = url as Partial<WireImage> | null
    return <p>旧轨迹未保存图片内容 · {legacy?.media_type} {legacy?.width && `${legacy.width} × ${legacy.height}`}</p>
  }
  return <div className="trace-image">
    <span>图片块 {slot + 1} · {image.call_id ? "工具返回" : "模型输入"} · {image.media_type}
      {image.width && image.height ? ` · ${image.width} × ${image.height}` : ""}
      {image.bytes !== undefined && " · " + fileSize(image.bytes)}</span>
    {image.state === "available"
      ? <details onToggle={event => setVisible(event.currentTarget.open)}><summary>预览发送的图片</summary>
        {visible && <ImageThumbnail endpoint={endpoint} file={{
          id: image.source_id || String(slot), name: "上游请求图片", size: image.bytes ?? 0,
          media_type: image.media_type, width: image.width, height: image.height,
        }} />}</details>
      : <p>{image.state === "deleted" ? "图片已删除" : "图片来源未确认，只有摘要"}</p>}
    <details><summary>图片信息</summary><code>{image.source_id && <>来源 ID {image.source_id}<br /></>}
      {image.call_id && <>工具调用 ID {image.call_id}<br /></>}
      {image.sha256 && <>SHA-256 {image.sha256}<br /></>}Base64 长度 {image.encoded_bytes}</code></details>
  </div>
}

function ModelOutput({ body, partial, failed }: { body: Record<string, unknown>; partial: string; failed: boolean }) {
  const output = body.output as { parts?: { part_kind: string; content?: string; tool_name?: string; args?: unknown; tool_call_id?: string }[]
    finish_reason?: string } | undefined
  const parts = output?.parts ?? []
  const hasText = parts.some(part => part.part_kind === "text")
  // 旧轨迹可能只保留了流式错误事件，没有提取出单独的错误原因。
  const upstreamErrors = Array.isArray(body.chunks) ? body.chunks.filter(chunk =>
    chunk?.error || chunk?.type === "error" || chunk?.type === "response.failed") : []
  return <>
    {!!upstreamErrors.length && <Payload label="上游错误事件" value={upstreamErrors} open />}
    {parts.map((part, index) => {
      if (part.part_kind === "text") return <Payload key={index} label="回复正文" value={part.content} open />
      if (part.part_kind === "tool-call") return <div key={index} className="trace-message">
        <strong>调用 {part.tool_name}</strong><small>调用 ID {part.tool_call_id}</small>
        <Payload label="调用参数" value={part.args} open /></div>
      return null
    })}
    {!hasText && partial && <Payload label="流式正文" value={partial} open />}
    {output?.finish_reason && <p>结束原因 <code>{output.finish_reason}</code></p>}
    <Payload label="上游响应 JSON" value={body.wire_response} open={failed || (!partial && !parts.length)} />
    <Payload label="SDK 输出" value={output} />
    <Payload label="上游流式事件" value={body.chunks} open={failed} />
    {!partial && !body.wire_response && !output && !body.chunks && <p>尚未收到响应正文。</p>}
  </>
}

export function ModelDetails({ endpoint, body, source, version, partial, navigation, status }: {
  endpoint: string; body: Record<string, unknown>; source?: string; version?: number; partial: string; navigation?: ModelNavigation
  status: string
}) {
  const wire = source === "上游"
  const failed = status === "failed"
  const [tab, setTab] = useState<"输入" | "输出" | "请求 JSON">(navigation?.tab ?? (failed || status === "interrupted" ? "输出" : "输入"))
  useEffect(() => { if (navigation) setTab(navigation.tab) }, [navigation])
  const inputs = useRef<HTMLDivElement>(null)
  const input = body.input as {
    messages?: Message[]; input?: Message[] | string; instructions?: string; tools?: unknown[]
  } | null
  const images = (body.wire_images ?? []) as WireImage[]
  const budget = body.image_budget as ImageBudget | undefined
  // 保留 input 项下标，图片定位和下载都使用实际请求里的位置。
  const messages: Message[] = input?.messages ?? (typeof input?.input === "string"
    ? [{ role: "user", content: input.input }] : input?.input ?? [])
  const count = messages.reduce((n, m) => {
    const content = m.type === "function_call_output" ? m.output : m.content
    return n + (Array.isArray(content) ? content.filter(p => p.type === "image_url" || p.type === "input_image").length : 0)
  }, 0)
  return <>
    <div className="trace-tabs" role="group" aria-label="模型调用详情">
      {(["输入", "输出", "请求 JSON"] as const).map(t => <button key={t} type="button" aria-pressed={tab === t}
        onClick={() => setTab(t)}>{t}</button>)}
    </div>
    {tab === "输入" && budget && <ImageBudgetDetails budget={budget} />}
    {tab === "输入" && (wire && input ? <div ref={inputs}>
      <div className="trace-summary">{messages.length} 条消息 · 输入 {count} 张图片
        {images.length > 0 && <div className="trace-actions">{images.map((_, slot) => <button key={slot} type="button"
          onClick={() => inputs.current?.querySelector<HTMLElement>(`[data-slot="${slot}"]`)?.focus()}>
          定位图片块 {slot + 1}</button>)}</div>}</div>
      {input.instructions && <Payload label="请求指令" value={input.instructions} />}
      {messages.map((m, mi) => {
        if (m.type === "function_call") return <div key={mi} className="trace-message">
          <strong>调用 {m.name}</strong><small>调用 ID {m.call_id}</small>
          <Payload label="调用参数" value={m.arguments} open />
        </div>
        const result = m.type === "function_call_output"
        if (!result && !m.role) return <Payload key={mi} label={m.type === "reasoning" ? "推理项" : m.type || "输入项"} value={m} />
        const content = result ? m.output : m.content
        const callId = m.call_id ?? m.tool_call_id
        if ((m.role === "system" || m.role === "developer") && typeof m.content === "string") {
          return <div className="trace-message" key={mi}><Payload label={roles[m.role] + "指令"} value={m.content} /></div>
        }
        return <div key={mi} className="trace-message">
          <strong>{result ? "工具结果" : roles[m.role || ""] || m.role} {m.name}</strong>
          {callId && <small>调用 ID {callId}</small>}
          {typeof content === "string" && <pre>{content}</pre>}
          {Array.isArray(content) && content.map((block, pi) => {
            if (block.type === "text" || block.type === "input_text" || block.type === "output_text")
              return <pre key={pi}>{block.text}</pre>
            if (block.type !== "image_url" && block.type !== "input_image")
              return <Payload key={pi} label={block.type || "内容块"} value={block} />
            const url = block.type === "input_image" ? block.image_url : (block.image_url as { url?: unknown })?.url
            const slot = images.findIndex(image => image.message === mi && image.part === pi)
            return <div key={pi} data-slot={slot} tabIndex={-1}><ImageBlock slot={slot} image={images[slot]}
              url={url} endpoint={endpoint + "/images/" + slot} /></div>
          })}
          {!!m.tool_calls?.length && <Payload label="请求的工具调用" value={m.tool_calls} open />}
        </div>
      })}
      {input.tools && <Payload label={`工具定义（${input.tools.length}）`} value={input.tools} />}
    </div> : source === "SDK" && input ? <Payload label="SDK 记录" value={input} open /> : <p>尚未采集到上游请求。</p>)}
    {tab === "输出" && <ModelOutput body={body} partial={partial} failed={failed} />}
    {tab === "请求 JSON" && <>
      {!wire ? <p>{source === "SDK" ? "仅有 SDK 记录。" : "尚未采集到上游请求。"}</p> : !version ? <p>旧轨迹未记录完整请求。</p>
        : images.some(i => i.state !== "available") && <p>部分图片已删除或不可用，此请求仅提供摘要。</p>}
      <RequestJSON endpoint={endpoint + "/request.json"} summary={input} redacted={body.redacted === true}
        available={wire && !!input && version === 1 && Array.isArray(body.wire_images) && images.every(i => i.state === "available")} />
    </>}
  </>
}
