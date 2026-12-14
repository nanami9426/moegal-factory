import { useEffect, useState } from "react"
import { Check, RotateCcw, Search } from "lucide-react"
import { useAccount } from "@/auth/session"
import { modelLabel, type ModelOption, type useModelCatalog } from "./use-model-catalog"
import "./model-settings.css"

interface SelectionProps {
  label: string
  options: ModelOption[]
  hidden: Set<string>
  onChange: (options: ModelOption[], visible: boolean) => void
}

function SelectAll({ label, options, hidden, onChange }: SelectionProps) {
  const selected = options.filter(model => !hidden.has(model.id)).length
  return (
    <label className="model-check-all">
      <input type="checkbox" checked={selected === options.length}
        ref={input => { if (input) input.indeterminate = selected > 0 && selected < options.length }}
        onChange={event => onChange(options, event.target.checked)} />
      <span>{label}</span>
      <span className="model-count" aria-hidden="true">{selected} / {options.length}</span>
    </label>
  )
}

/**
 * 仅暂存本次编辑的勾选变化，其他模型沿用账号最新设置，包括目录里暂时缺席的模型。
 * @param props.models 与聊天共用的完整模型目录及刷新操作。
 */
export function ModelSettings({ models }: { models: ReturnType<typeof useModelCatalog> }) {
  const { user, updateModelVisibility } = useAccount()
  const { catalog, groups, loading, settingsError: error, refresh } = models
  const [query, setQuery] = useState("")
  const [changes, setChanges] = useState(new Map<string, boolean>())
  const [status, setStatus] = useState<"idle" | "saving" | "saved" | "failed">("idle")
  const saving = status === "saving"
  useEffect(() => { void refresh() }, [refresh])

  const saved = user.hidden_model_ids ?? []
  const hidden = new Set(saved)
  for (const [id, visible] of changes) {
    if (visible) hidden.delete(id)
    else hidden.add(id)
  }
  const dirty = hidden.size !== saved.length || saved.some(id => !hidden.has(id))
  const keyword = query.trim().toLowerCase()
  const results = groups.map(group => ({
    ...group, models: group.models.filter(model => model.name.toLowerCase().includes(keyword)
      || model.id.toLowerCase().includes(keyword)),
  })).filter(group => group.models.length > 0)
  const matches = results.flatMap(group => group.models)
  const options = catalog?.models ?? []
  const noneSelected = options.length > 0 && options.every(model => hidden.has(model.id))

  function change(options: ModelOption[], visible: boolean): void {
    const next = new Map(changes)
    for (const model of options) next.set(model.id, visible)
    setChanges(next)
    setStatus("idle")
  }

  function reset(): void {
    setChanges(new Map(saved.map(id => [id, true])))
    setStatus("idle")
    setQuery("")
  }

  async function save(): Promise<void> {
    setStatus("saving")
    try {
      await updateModelVisibility([...hidden])
      setChanges(new Map())
      setStatus("saved")
    } catch {
      setStatus("failed")
    }
  }

  return (
    <section className="model-settings">
      <h1 id="settings-heading">模型</h1>
      <p className="model-description">勾选要在聊天选择框中显示的模型。新增模型默认显示。</p>
      <div className="model-filters">
        <label className="model-search">
          <Search aria-hidden="true" />
          <input type="search" aria-label="搜索模型" placeholder="搜索模型或供应商" value={query}
            onChange={event => setQuery(event.target.value)} />
        </label>
        <button type="button" disabled={loading || saving} onClick={refresh}
          aria-label="刷新模型列表" title="刷新模型列表"><RotateCcw aria-hidden="true" /></button>
      </div>
      {error && <p className="model-settings-error" role="alert">{error}</p>}
      {loading && !catalog && <p className="model-empty" role="status">正在获取模型…</p>}
      {catalog && !matches.length && <p className="model-empty" role="status">
        {options.length ? "没有匹配的模型" : "当前没有可用的模型。"}
      </p>}
      {!!matches.length && <fieldset disabled={saving}>
        <SelectAll label={keyword ? "全选搜索结果" : "全选"} options={matches} hidden={hidden} onChange={change} />
        {results.map(group => (
          <div className="model-provider" role="group" aria-label={group.name} key={group.key}>
            <SelectAll label={group.name} options={group.models} hidden={hidden} onChange={change} />
            {group.models.map(model => (
              <label className="model-check" key={model.id} title={model.id}>
                <input type="checkbox" checked={!hidden.has(model.id)}
                  onChange={event => change([model], event.target.checked)} />
                <span>{modelLabel(model)}</span>
              </label>
            ))}
          </div>
        ))}
      </fieldset>}
      <div className="model-settings-actions">
        {noneSelected ? <p className="model-settings-error" role="alert">请至少勾选一个可用模型。</p>
          : status === "failed" ? <p className="model-settings-error" role="alert">保存失败，请重试。</p>
          : status === "saved" && <p role="status"><Check aria-hidden="true" />已保存</p>}
        <button type="button" disabled={saving || !hidden.size} onClick={reset}>恢复默认</button>
        <button type="button" className="model-save" onClick={save}
          disabled={!dirty || saving || loading || noneSelected || (!options.length && !!hidden.size)}>
          {saving ? "保存中…" : "保存更改"}
        </button>
      </div>
    </section>
  )
}
