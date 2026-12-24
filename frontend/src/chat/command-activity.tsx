import { ChevronRight, LoaderCircle, SquareTerminal } from "lucide-react"

import { executionNames } from "@/auth/session"
import type { Execution } from "./session"

function isWorkspaceListing(command: string) {
  const steps = command.trim().split(/\s*(?:&&|\|)\s*/)
  const list = /^ls(?:\s+-[a-zA-Z]+)*(?:\s+(?:\.|\/workspace\/?))?$/
  const find = /^find\s+(?:\.|\/workspace\/?)(?:\s+(?:-maxdepth\s+\d+|-not|-path\s+'[\w.*\-/]+'))*$/
  const formatting = /^(?:echo\s+["']-+["']|head\s+-\d+)$/
  return (list.test(steps[0]) || find.test(steps[0])) && steps.every(step => list.test(step) || find.test(step) || formatting.test(step))
}

function commandTitle({ description, command }: Execution) {
  if (description?.trim()) return description.trim()
  if (isWorkspaceListing(command)) return "查看工作区文件"
  if (/^git status\s*$/.test(command)) return "查看 Git 状态"
  if (/^npm run build\s*$/.test(command)) return "构建项目"
  if (/^(?:python -m )?pytest(?: -q)?\s*$/.test(command)) return "运行测试"
  return "执行终端命令"
}

function commandStatus({ status, exit_code }: Execution) {
  switch (status) {
    case "running": return { label: "运行中", tone: "active" }
    case "failed": return { label: "执行失败", tone: "error" }
    case "interrupted": return { label: "已中断", tone: "warning" }
    case "completed":
      if (exit_code === null) return { label: "已结束", tone: "muted" }
      if (exit_code === 0) return { label: "已完成", tone: "muted" }
      return { label: `退出码 ${exit_code}`, tone: "warning" }
  }
}

export function CommandActivity({ execution }: { execution: Execution }) {
  const { command, stdout, stderr, truncated } = execution
  const { label, tone } = commandStatus(execution)

  return (
    <details className="command-activity">
      <summary>
        <SquareTerminal className="command-icon" aria-hidden="true" />
        <span className="command-preview">{commandTitle(execution)}</span>
        <span className="command-status" data-tone={tone}>
          {execution.status === "running" && <LoaderCircle className="spinner" aria-hidden="true" />}
          {label}
        </span>
        <ChevronRight className="command-chevron" aria-hidden="true" />
      </summary>
      <div className="command-details">
        <p className="command-environment">执行环境 · {executionNames[execution.execution_environment ?? "sandbox"]}</p>
        <dl className="command-input">
          <dt className="sr-only">命令</dt>
          <dd>
            <span className="command-prompt" data-environment={execution.execution_environment} aria-hidden="true" />
            <pre><code>{command}</code></pre>
          </dd>
        </dl>
        {(stdout || stderr || truncated) && (
          <div className="command-result">
            {(stdout || stderr) && (
              <dl>
                {stdout && <><dt className="sr-only">标准输出</dt><dd><pre>{stdout}</pre></dd></>}
                {stderr && <><dt className="command-error">标准错误</dt><dd><pre>{stderr}</pre></dd></>}
              </dl>
            )}
            {truncated && <p className="command-truncated">输出已截断</p>}
          </div>
        )}
      </div>
    </details>
  )
}
