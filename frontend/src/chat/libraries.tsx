import { createContext, memo, useContext, useLayoutEffect, useState, type ReactNode } from "react"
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

function CombinedLibraries({ page, children }: { page: Page; children: ReactNode }) {
  const { secondary, active } = useConnections()
  const first = useLibrary(page)
  const [snapshot, publish] = useState<Library | null>(null)
  const second = secondary && secondary.scope === snapshot?.account.scope ? snapshot : null
  const libraries = second ? [first, second] : [first]
  const selected = libraries.find(item => item.account.source === active)
  return <>
    {secondary && <Session.Provider key={secondary.scope} value={secondary}>
      <SecondaryLibrary page={page} publish={publish} />
    </Session.Provider>}
    {selected && <Libraries.Provider value={libraries}>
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
