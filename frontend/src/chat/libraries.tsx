import { createContext, memo, useContext, useLayoutEffect, useState, type ReactNode } from "react"
import { Link, Navigate, useLocation } from "react-router"
import { sourceNames } from "@/api/client"
import { NotFound } from "@/not-found"
import { Session, useAccount, useConnections, type AccountSession } from "@/auth/session"
import { useExecutionEnvironment } from "@/auth/use-execution-environment"
import { useProjects } from "@/workspaces/use-projects"
import { useChat } from "./use-chat"

interface Page {
  workspaceId: string | null
  sessionId: string | null
  settings: boolean
}

export interface Library {
  account: AccountSession
  environment: ReturnType<typeof useExecutionEnvironment>
  projects: ReturnType<typeof useProjects>
  chat: ReturnType<typeof useChat>
}

const Libraries = createContext<Library[]>([])

export function useLibraries() {
  const libraries = useContext(Libraries)
  const { active } = useConnections()
  const current = libraries.find(item => item.account.source === active)
  if (!current) throw new Error("当前来源尚未登录。")
  return { libraries, current }
}

/** 一个账号始终持有自己的目录、待发队列和模型。只订阅当前页面对应的会话。 */
function useLibrary(page: Page): Library {
  const account = useAccount()
  const selected = useConnections().active === account.source
  const environment = useExecutionEnvironment()
  const projects = useProjects()
  const chat = useChat(projects, selected ? page.workspaceId : null, selected ? page.sessionId : null,
    !selected || page.settings)
  return { account, environment, projects, chat }
}

// 云端登录、掉线和切换账号只挂载或移除这个组件。避免重建本机输入框、中断上传和丢失焦点。
// 通过布局效果在浏览器绘制前交付最新快照。仅父组件接收快照时，无需重新计算同一份状态。
const SecondaryLibrary = memo(function SecondaryLibrary({ page, publish }: {
  page: Page
  publish: (library: Library | null) => void
}) {
  const library = useLibrary(page)
  useLayoutEffect(() => { publish(library) }, [library, publish])
  useLayoutEffect(() => () => publish(null), [publish])
  return null
})

const unselected: Page = { workspaceId: null, sessionId: null, settings: true }

/** 复制到新标签页的链接只有记录 ID。先匹配各端已有目录，未确认归属前不向任何一端请求正文。 */
function ResolveRecord({ page, libraries }: { page: Page; libraries: Library[] }) {
  const location = useLocation()
  const { secondary, cloudState, requestLogin, refreshCloud } = useConnections()
  const target = { pathname: location.pathname, search: location.search, hash: location.hash }
  const pending = cloudState === "loading" || (secondary && libraries.length < 2) || libraries.some(({ chat, projects }) =>
    page.sessionId ? chat.history.loading : !projects.loaded && !projects.error)
  if (pending) return <main className="auth-page" role="status">正在查找记录…</main>
  const matches = libraries.flatMap(({ account, chat, projects }) => {
    const name = page.sessionId
      ? chat.history.sessions.find(row => row.session_id === page.sessionId)?.title
      : projects.items.find(project => project.id === page.workspaceId)?.name
    return name === undefined ? [] : [{ account, name }]
  })
  if (matches.length === 1) {
    return <Navigate replace to={target} state={{ accountScope: matches[0].account.scope }} />
  }
  if (matches.length > 1) {
    return <main className="auth-page"><section>两边都有相同编号的记录，请选择要打开的记录。
      {matches.map(({ account, name }) => <Link key={account.scope} className="auth-back" replace
        to={target} state={{ accountScope: account.scope }}>{sourceNames[account.source]} · {name}</Link>)}
    </section></main>
  }
  if (cloudState === "guest" || cloudState === "offline") {
    return <main className="auth-page"><section>
      {cloudState === "guest" ? <>本机未找到这条记录。登录后才能查看云端聊天和项目。
        <button className="cloud-sign-in" onClick={() => requestLogin("link")}>登录云端</button></> :
        <>云端未连接。<button className="cloud-sign-in" onClick={refreshCloud}>重新连接云端</button></>}
      <Link className="auth-back" to="/">返回首页</Link>
    </section></main>
  }
  return <NotFound message={page.sessionId ? "找不到这段聊天" : "找不到这个项目"} />
}

function CombinedLibraries({ page, children }: { page: Page; children: ReactNode }) {
  const { secondary, active, cloudState } = useConnections()
  const location = useLocation()
  const resolving = !!(page.sessionId || page.workspaceId) && cloudState !== "unconfigured" && !location.state?.accountScope
  const selection = resolving ? unselected : page
  const first = useLibrary(selection)
  const [snapshot, publish] = useState<Library | null>(null)
  const second = secondary && secondary.scope === snapshot?.account.scope ? snapshot : null
  const libraries = second ? [first, second] : [first]
  const selected = libraries.find(item => item.account.source === active)
  return <>
    {secondary && <Session.Provider key={secondary.scope} value={secondary}>
      <SecondaryLibrary page={selection} publish={publish} />
    </Session.Provider>}
    {resolving ? <ResolveRecord page={page} libraries={libraries} /> : selected && <Libraries.Provider value={libraries}>
      <Session.Provider key={selected.account.scope} value={selected.account}>{children}</Session.Provider>
    </Libraries.Provider>}
  </>
}

export function ChatLibraries({ page, children }: { page: Page; children: ReactNode }) {
  const { primary } = useConnections()
  return <Session.Provider key={primary.scope} value={primary}>
    <CombinedLibraries page={page}>{children}</CombinedLibraries>
  </Session.Provider>
}
