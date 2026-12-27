import { ChevronDown, Cloud, Monitor, TriangleAlert } from "lucide-react"
import { DropdownMenu, DropdownMenuContent, DropdownMenuRadioGroup, DropdownMenuRadioItem,
  DropdownMenuTrigger } from "@/components/ui/dropdown-menu"
import { fixedLocation, sourceNames, type DataSource } from "@/api/client"
import { executionNames, useConnections, type ExecutionEnvironment } from "./session"
import type { useExecutionEnvironment } from "./use-execution-environment"

type Environment = ReturnType<typeof useExecutionEnvironment>

/** 两个入口使用同一份默认位置，登录成功前不切换数据来源。 */
function useLocationChoice() {
  const { active, primary, defaultSource, setDefault, cloudState, requestLogin } = useConnections()
  const dual = primary.source === "local" && cloudState !== "unconfigured"
  function choose(source: DataSource, reason: "chat" | "preference") {
    if (source === "cloud" && cloudState === "guest") requestLogin(reason)
    else if (source === "local" || cloudState === "online") setDefault(source)
  }
  return { active, primary, defaultSource, dual, cloudState, choose }
}

export function ExecutionSettings({ status, saving, error, refresh, select }: Environment) {
  const { active, primary, defaultSource, cloudState, choose } = useLocationChoice()
  if (active !== "legacy") {
    return <section className="execution-settings">
      <h1 id="settings-heading">默认位置</h1>
      <p>这里的选择与主页右上角同步，也是创建项目时的默认位置。已有聊天、项目和附件保留原位置。</p>
      <fieldset>
        <legend className="sr-only">默认位置</legend>
        {(["local", "cloud"] as const).map(source => {
          const local = source === "local"
          if (local && primary.source === "cloud") return null
          const Icon = local ? Monitor : Cloud
          const enabled = local || primary.source === "cloud" || cloudState === "online" || cloudState === "guest"
          return <label className="environment-choice" data-active={defaultSource === source} key={source}>
            <Icon aria-hidden="true" />
            <span>
              <strong>{executionNames[fixedLocation[source]]}</strong>
              <span>{local ? "项目、聊天和任务保存在本机。PowerShell 使用当前 Windows 账号运行。"
                : "项目和聊天归云端账号所有。关闭工作台后，云端服务仍能处理后台任务。"}</span>
              {local && <span className="environment-warning"><TriangleAlert />本机命令没有沙箱隔离。</span>}
              {(!enabled || !local && cloudState === "guest") && <span className="environment-warning">
                {cloudState === "unconfigured" ? "本机入口尚未配置云端服务。" : "请先连接并登录云端。"}
              </span>}
            </span>
            <input type="radio" name="source" checked={source === defaultSource} disabled={!enabled}
              aria-label={executionNames[fixedLocation[source]]} onChange={() => choose(source, "preference")} />
          </label>
        })}
      </fieldset>
      <p role="status">新建时默认使用{sourceNames[defaultSource]}</p>
    </section>
  }
  return <section className="execution-settings">
    <h1 id="settings-heading">执行环境</h1>
    <p>选择普通聊天的执行环境和新项目的默认位置。选择会自动保存到当前账号。已有项目和已提交的任务保留原来的位置。</p>
    {status && <fieldset disabled={saving} aria-busy={saving}>
      <legend className="sr-only">执行环境</legend>
      {(["sandbox", "windows"] as const).map(value => {
        const local = value === "windows"
        const Icon = local ? Monitor : Cloud
        const available = local ? status.windows_available : status.sandbox_available
        const active = status.environment === value
        return <label className="environment-choice" data-active={active} key={value}>
          <Icon aria-hidden="true" />
          <span>
            <strong>{executionNames[value]}</strong>
            <span id={value + "-details"}>
              {local ? "文件保存在运行 Harness 的 Windows 电脑上，使用 PowerShell 处理。"
                : "文件保存在云端文件服务中，使用 Linux 沙箱里的 Bash 处理。"}
              {local && <span className="environment-warning">
                <TriangleAlert aria-hidden="true" />
                当前没有沙箱隔离。
              </span>}
              {!available && <span className="environment-warning">
                {local ? "命令当前不可用，需在装有 PowerShell 的 Windows 电脑上运行 Harness。" : "命令当前不可用，请检查云端沙箱配置。"}
                仍可保存选择，命令不会自动切换到其他环境。
              </span>}
            </span>
          </span>
          <input type="radio" name="execution" value={value} checked={active} aria-label={executionNames[value]}
            aria-describedby={value + "-details"} onChange={() => void select(value)} />
        </label>
      })}
    </fieldset>}
    {error ? <p role="alert">{error} <button type="button" onClick={refresh}>重新读取</button></p> :
      <p role="status">{!status ? "正在读取执行环境…" : saving ? "正在保存…" : "当前选择 · " + executionNames[status.environment]}</p>}
  </section>
}

export function ExecutionNotice({ preferences, project, newChat, environment }: {
  preferences: Environment
  project: boolean
  newChat: boolean
  environment?: ExecutionEnvironment
}) {
  const { status, saving, error } = preferences
  const { active, dual, cloudState, choose } = useLocationChoice()
  if (!environment) {
    if (!project && (saving || error)) {
      return <span className="execution-notice" role="status">{error ? "执行环境未确认" : "正在保存执行环境…"}</span>
    }
    return null
  }
  const local = environment === "windows"
  const available = local ? status?.windows_available : status?.sandbox_available
  const detail = available === false ? "命令不可用" : local ? "无沙箱隔离" : ""
  const Icon = local ? Monitor : Cloud
  const title = [executionNames[environment], detail].filter(Boolean).join(" · ")
  const label = local ? sourceNames.local : sourceNames.cloud
  const current = <><Icon aria-hidden="true" />{label}</>
  if (project || !newChat || (!dual && active !== "legacy")) {
    return <span className={project ? "execution-notice project-location" : "execution-notice"} title={title}>
      {current}
    </span>
  }

  return <DropdownMenu>
    <DropdownMenuTrigger className="execution-notice" title={title} aria-label={"选择聊天位置，当前为" + label}>
      {current}<ChevronDown aria-hidden="true" />
    </DropdownMenuTrigger>
    <DropdownMenuContent className="model-menu picker-options" align="end" aria-label="聊天位置">
      <DropdownMenuRadioGroup value={environment} onValueChange={(value: ExecutionEnvironment) => {
        if (active === "legacy") void preferences.select(value)
        else choose(value === "windows" ? "local" : "cloud", "chat")
      }}>
        <DropdownMenuRadioItem value="windows" closeOnClick>
          <Monitor aria-hidden="true" />{executionNames.windows}
        </DropdownMenuRadioItem>
        <DropdownMenuRadioItem value="sandbox" closeOnClick
          disabled={dual && (cloudState === "loading" || cloudState === "offline")}>
          <Cloud aria-hidden="true" />{executionNames.sandbox}
          {dual && cloudState === "offline" && <small>未连接</small>}
        </DropdownMenuRadioItem>
      </DropdownMenuRadioGroup>
    </DropdownMenuContent>
  </DropdownMenu>
}
