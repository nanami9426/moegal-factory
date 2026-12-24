import { Cloud, Monitor, TriangleAlert } from "lucide-react"
import { executionNames, type ExecutionEnvironment } from "./session"
import type { useExecutionEnvironment } from "./use-execution-environment"

type Environment = ReturnType<typeof useExecutionEnvironment>

export function ExecutionSettings({ status, saving, error, refresh, select }: Environment) {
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

export function ExecutionNotice({ preferences, project, environment, open }: {
  preferences: Environment
  project: boolean
  environment?: ExecutionEnvironment
  open: () => void
}) {
  const { status, saving, error } = preferences
  if (!project && (error || saving)) {
    return <button type="button" className="execution-notice" data-warning="true" onClick={open} title="打开执行环境设置">
      <TriangleAlert aria-hidden="true" />{error ? "执行环境未确认" : "正在保存执行环境…"}
    </button>
  }
  if (!environment) return null
  const local = environment === "windows"
  const available = local ? status?.windows_available : status?.sandbox_available
  const detail = available === false ? "命令不可用" : local ? "无沙箱隔离" : ""
  const Icon = !project && detail ? TriangleAlert : local ? Monitor : Cloud
  const label = <>
    <Icon aria-hidden="true" />
    <span>{executionNames[environment]}{detail && <span className="execution-detail"><span> · </span>{detail}</span>}</span>
  </>
  return project
    ? <span className="execution-notice project-location" data-warning={!!detail} title="项目创建时已确定位置">{label}</span>
    : <button type="button" className="execution-notice" data-warning={!!detail} onClick={open} title="打开执行环境设置">{label}</button>
}
