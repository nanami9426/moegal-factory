import { useEffect, useState } from "react"
import { Dialog } from "@base-ui/react/dialog"
import { ArrowUp, FileText, Folder, FolderOpen, RefreshCw, X } from "lucide-react"
import { useAccount } from "../auth/session"

interface Entry { name: string; kind: "directory" | "file" }
type Contents = { entries: Entry[] } | { content: string } | { error: string }

export function FilePanel({ workspaceId, name, revision }: { workspaceId: string; name: string; revision: string }) {
  const [open, setOpen] = useState(false)
  return <Dialog.Root open={open} onOpenChange={setOpen}>
    <Dialog.Trigger className="rail-icon file-trigger" aria-label="查看项目文件" title="查看项目文件"><FolderOpen size={19} /></Dialog.Trigger>
    <Dialog.Portal><Dialog.Backdrop className="history-backdrop" />
      <Dialog.Popup className="project-files" aria-describedby={undefined}>
        <header><div><Dialog.Title>项目文件</Dialog.Title><span>{name}</span></div>
          <Dialog.Close className="rail-icon" aria-label="关闭项目文件"><X size={18} /></Dialog.Close>
        </header>
        {open && <Browser key={workspaceId} workspaceId={workspaceId} revision={revision} />}
      </Dialog.Popup>
    </Dialog.Portal>
  </Dialog.Root>
}

function Browser({ workspaceId, revision }: { workspaceId: string; revision: string }) {
  const { request } = useAccount()
  const [path, setPath] = useState("")
  const [kind, setKind] = useState<Entry["kind"]>("directory")
  const [reload, setReload] = useState(0)
  const [data, setData] = useState<Contents | null>(null)
  useEffect(() => {
    const controller = new AbortController()
    async function load() {
      try {
        const route = kind === "directory" ? "files" : "file"
        const res = await request("/workspaces/" + workspaceId + "/" + route + "?path=" + encodeURIComponent(path),
          { signal: controller.signal, cache: "no-store" })
        const value = await res.json()
        if (!res.ok) throw new Error(typeof value.detail === "string" ? value.detail : "暂时无法读取。")
        if (!controller.signal.aborted) setData(kind === "directory" ? { entries: value } : { content: value.content })
      } catch (error) {
        if (!controller.signal.aborted) setData({ error: error instanceof Error ? error.message : "暂时无法读取。" })
      }
    }
    void load()
    return () => controller.abort()
  }, [request, workspaceId, path, kind, revision, reload])

  function navigate(next: string, type: Entry["kind"]) {
    setData(null)
    setKind(type)
    setPath(next)
  }
  return <>
    <div className="file-path">
      {path && <button className="rail-icon" aria-label="上一级目录"
        onClick={() => navigate(path.split("/").slice(0, -1).join("/"), "directory")}><ArrowUp size={16} /></button>}
      <span>{path || "项目根目录"}</span>
      <button className="rail-icon" aria-label="刷新文件" onClick={() => setReload(v => v + 1)}><RefreshCw size={16} /></button>
    </div>
    <div className="file-body">
      {!data ? <p role="status">正在读取…</p> : "error" in data ? <p role="alert">{data.error}</p>
        : "content" in data ? <pre aria-label="文件正文">{data.content}</pre>
        : data.entries.length ? <ul>{data.entries.map(entry => <li key={entry.name}>
          <button onClick={() => navigate(path ? path + "/" + entry.name : entry.name, entry.kind)}>
            {entry.kind === "directory" ? <Folder size={17} /> : <FileText size={17} />}{entry.name}
          </button></li>)}</ul> : <p>目录为空</p>}
    </div>
  </>
}
