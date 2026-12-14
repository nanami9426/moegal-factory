import { BookOpen, ChevronRight, ExternalLink, LoaderCircle, Search } from "lucide-react"
import type { WebCard } from "./session"
import "./web-activity.css"

function webStatus(card: WebCard) {
  const search = card.kind === "search"
  if (card.status === "running") return { text: search ? "搜索中" : "阅读中", tone: "active" }
  if (card.status === "failed") return { text: search ? "搜索失败" : "读取失败", tone: "error" }
  if (card.status === "interrupted") return { text: "已中断", tone: "warning" }
  if (!search) return card.truncated ? { text: "已截断", tone: "warning" } : { text: "已完成", tone: "muted" }
  const count = card.sources.length
  if (card.warnings.length) return { text: `部分失败 · ${count} 个来源`, tone: "warning" }
  return { text: count ? `找到 ${count} 个来源` : "未找到结果", tone: "muted" }
}

function sourceLink(value: string) {
  try {
    const url = new URL(value)
    if ((url.protocol === "https:" || url.protocol === "http:") && !url.username && !url.password) return url
  } catch {
    // 兼容历史中无法解析的链接，只显示纯文本。
  }
}

export function WebActivity({ card }: { card: WebCard }) {
  const search = card.kind === "search"
  const Icon = search ? Search : BookOpen
  const { text, tone } = webStatus(card)
  return (
    <details className="command-activity web-activity">
      <summary>
        <Icon className="command-icon" aria-hidden="true" />
        <span className="command-preview">{search ? "搜索网页" : "阅读网页"}</span>
        <span className="command-status" data-tone={tone} aria-live="polite">
          {card.status === "running" && <LoaderCircle className="spinner" aria-hidden="true" />}
          {text}
        </span>
        <ChevronRight className="command-chevron" aria-hidden="true" />
      </summary>
      <div className="web-details">
        {search && <ul className="web-queries" aria-label="搜索词">
          {card.queries.map(query => <li key={query}>{query}</li>)}
        </ul>}
        {card.error && <p className="web-error">{card.error}</p>}
        {card.warnings.map(warning => <p className="web-warning" key={warning}>{warning}</p>)}
        {card.sources.length > 0 && (
          <ol className="web-sources" aria-label="网页来源">
            {card.sources.map(source => {
              const url = sourceLink(source.url)
              return <li key={source.url}>
                {url ? (
                  <a href={url.href} target="_blank" rel="noopener noreferrer">
                    <span>{source.title || source.url} <ExternalLink aria-hidden="true" /></span>
                    <small>{url.hostname}</small>
                  </a>
                ) : <span>{source.title || source.url}</span>}
                {source.snippet && <p>{source.snippet}</p>}
              </li>
            })}
          </ol>
        )}
        {!search && card.status === "completed" && (
          <p>已读取 {card.characters.toLocaleString("zh-CN")} 个字符{card.truncated && "，正文已截断"}</p>
        )}
      </div>
    </details>
  )
}
