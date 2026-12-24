import { useEffect, useMemo, useState } from 'react'
import type { ApiClient } from '../api/client'
import type {
  AgentDefinitionViewWire,
  AgentPresetCatalogWire,
  ModelRefWire,
  ProviderCatalogWire,
  SelectionChoiceWire,
  ToolCatalogWire,
} from '../api/types'
import { commandId } from './lib/editor'
import { CopyButton } from './lib/markdownParts'
import { formatAgentPresetDisplay } from './lib/presets'

const EFFORT_OPTIONS: Array<{ value: string; label: string }> = [
  { value: '', label: '继承（会话设置）' },
  { value: 'model_default', label: '模型默认' },
  { value: 'low', label: '低' },
  { value: 'medium', label: '中' },
  { value: 'high', label: '高' },
]

export function effortChoice(value: string): SelectionChoiceWire | null {
  if (value === '') return null
  if (value === 'model_default') return { mode: 'model_default' }
  return { mode: 'explicit', value }
}

export function parseModelRef(value: string): ModelRefWire | null {
  if (value === '') return null
  const slash = value.indexOf('/')
  const provider_id = slash > 0 ? value.slice(0, slash) : ''
  const model_id = value.slice(slash + 1)
  if (!provider_id || !model_id) throw new Error('模型格式应为 provider/model')
  return { provider_id, model_id }
}

export function generationKey(choice: SelectionChoiceWire | null): string {
  if (choice === null) return ''
  if (choice.mode === 'model_default') return 'model_default'
  return choice.mode === 'explicit' ? choice.value : ''
}

export interface AgentPrefill {
  definitionId?: string
  sourceRevision?: number
  name: string
  purpose: string
  prompt: string
  tools: 'all' | 'list'
  selected: string[]
  model: string
  effort: string
  expected_head_revision: number
}

const EMPTY_AGENT_FORM: AgentPrefill = {
  name: '',
  purpose: '',
  prompt: '',
  tools: 'all',
  selected: [],
  model: '',
  effort: '',
  expected_head_revision: 0,
}

export function presetPrefill(row: AgentPresetCatalogWire['presets'][number]): AgentPrefill {
  const display = formatAgentPresetDisplay(row)
  // Fixed preset prompts are not copied into editable user definitions.
  return {
    name: `${display.title} 自定义`,
    purpose: display.description,
    prompt: '',
    tools: row.access === 'read' ? 'list' : 'all',
    selected: row.access === 'read' ? ['read', 'ls', 'find', 'grep'] : [],
    model: '',
    effort: '',
    expected_head_revision: 0,
  }
}

export function agentPrefill(agent: AgentDefinitionViewWire): AgentPrefill {
  const source = agent.source
  const requirements = source?.tool_requirements ?? []
  const required = requirements.filter((item) => item.requirement === 'required').map((item) => item.name)
  return {
    definitionId: agent.definition_id,
    sourceRevision: agent.source_revision ?? undefined,
    name: source?.name ?? agent.definition_id,
    purpose: source?.description ?? '',
    prompt: source?.role_prompt ?? '',
    tools: required.length === 0 ? 'all' : 'list',
    selected: required,
    model:
      source && source.model_selection !== 'invoking_active'
        ? `${source.model_selection.provider_id}/${source.model_selection.model_id}`
        : '',
    effort: generationKey(source?.generation_selection ?? null),
    expected_head_revision: agent.head?.row_version ?? 0,
  }
}

/**
 * Preset model/thinking preferences plus the few-field custom agent save.
 * Preset prompts and tool policy are fixed (D04); prompt/tool edits require
 * copying into a custom agent. Advanced fields stay on the definition editor.
 */
export function AgentPresetsPanel({
  client,
  workspace,
  connection,
  workspaceName,
  onDirtyChange,
  onOpenDefinition,
}: {
  client: ApiClient
  workspace: string
  connection: string
  workspaceName?: string
  onDirtyChange?: (dirty: boolean) => void
  onOpenDefinition?: (definitionId: string) => void
}) {
  const [catalog, setCatalog] = useState<AgentPresetCatalogWire | null>(null)
  const [agents, setAgents] = useState<AgentDefinitionViewWire[]>([])
  const [providers, setProviders] = useState<ProviderCatalogWire[]>([])
  const [tools, setTools] = useState<ToolCatalogWire[]>([])
  const [edits, setEdits] = useState<Record<string, { model: string; effort: string }>>({})
  const [prefill, setPrefill] = useState<AgentPrefill | null>(null)
  const [formOpen, setFormOpen] = useState(false)
  const [pendingPrefill, setPendingPrefill] = useState<AgentPrefill | null>(null)
  const [filterMode, setFilterMode] = useState<'all' | 'readonly_available' | 'available'>('all')
  const [customDirty, setCustomDirty] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [busy, setBusy] = useState(false)

  const applyCatalog = (
    presets: AgentPresetCatalogWire,
    definitions: AgentDefinitionViewWire[],
    catalogs: { providers: ProviderCatalogWire[]; tools: ToolCatalogWire[] },
    forceResetEdits = false,
  ) => {
    setCatalog(presets)
    setAgents(definitions)
    setProviders(catalogs.providers)
    setTools(catalogs.tools)
    setEdits((current) => {
      const next: Record<string, { model: string; effort: string }> = {}
      for (const row of presets.presets) {
        const saved = {
          model: row.preference?.model
            ? `${row.preference.model.provider_id}/${row.preference.model.model_id}`
            : '',
          effort: generationKey(row.preference?.generation ?? null),
        }
        next[row.definition_id] = forceResetEdits ? saved : (current[row.definition_id] ?? saved)
      }
      return next
    })
  }

  const load = async (savedPresetId?: string) => {
    try {
      const [presets, definitions, catalogs] = await Promise.all([
        client.agentPresets(workspace),
        client.listAgentDefinitions(),
        client.editorCatalogs(),
      ])
      if (savedPresetId) {
        setEdits(current => {
          const copy = { ...current }
          delete copy[savedPresetId]
          return copy
        })
      }
      applyCatalog(presets, definitions, catalogs, !savedPresetId)
    } catch (e) {
      setError((e as Error).message)
    }
  }

  useEffect(() => {
    let cancelled = false
    setCatalog(null)
    setAgents([])
    setProviders([])
    setTools([])
    setEdits({})
    setPrefill(null)
    setFormOpen(false)
    setPendingPrefill(null)
    setCustomDirty(false)
    setError('')
    setNotice('')
    onDirtyChange?.(false)
    void (async () => {
      try {
        const [presets, definitions, catalogs] = await Promise.all([
          client.agentPresets(workspace),
          client.listAgentDefinitions(),
          client.editorCatalogs(),
        ])
        if (cancelled) return
        applyCatalog(presets, definitions, catalogs, true)
      } catch (e) {
        if (!cancelled) setError((e as Error).message)
      }
    })()
    return () => {
      cancelled = true
    }
  }, [client, workspace, onDirtyChange])

  const presetRowDirty = (row: AgentPresetCatalogWire['presets'][number]) => {
    const edit = edits[row.definition_id]
    if (!edit) return false
    const savedModel = row.preference?.model
      ? `${row.preference.model.provider_id}/${row.preference.model.model_id}`
      : ''
    const savedEffort = generationKey(row.preference?.generation ?? null)
    return edit.model !== savedModel || edit.effort !== savedEffort
  }

  const presetsDirty = catalog?.presets.some(presetRowDirty) ?? false
  useEffect(() => {
    onDirtyChange?.(presetsDirty || customDirty)
  }, [presetsDirty, customDirty, onDirtyChange])

  const modelOptions = useMemo(
    () =>
      providers.flatMap((provider) =>
        provider.models.map((model) => ({
          value: `${provider.provider_id}/${model.model_id}`,
          label: `${provider.provider_id} / ${model.model_id}${model.active ? '（全局默认）' : ''}`,
        })),
      ),
    [providers],
  )

  const savePreset = async (definitionId: string) => {
    if (catalog === null) return
    const edit = edits[definitionId]
    if (edit === undefined) return
    const matchedRow = catalog.presets.find(p => p.definition_id === definitionId)
    const displayTitle = matchedRow ? formatAgentPresetDisplay(matchedRow).title : definitionId
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const model = parseModelRef(edit.model)
      const generation = effortChoice(edit.effort)
      const value = await client.putAgentPreset(workspace, definitionId, {
        command_id: commandId('preset_pref'),
        definition_id: definitionId,
        preference: {
          definition_id: definitionId,
          ...(model !== null ? { model } : {}),
          ...(generation !== null ? { generation } : {}),
        },
        expected_revision: catalog.revision,
      })
      setNotice(`已保存「${displayTitle}」的偏好（版本 ${value.revision}）；下次执行该预设时生效。`)
      await load(definitionId)
    } catch (e) {
      setError(`${(e as Error).message}；已刷新为服务端当前状态，请重试。`)
      await load()
    } finally {
      setBusy(false)
    }
  }

  const customAgents = agents.filter((agent) => agent.origin === 'user')
  // The desired-source YAML OCC is document-level: the current store revision
  // is the max across definitions, like the old editor.
  const sourceRevision = Math.max(0, ...agents.map((agent) => agent.source_revision ?? 0))

  const matchesFilter = (access: 'read' | 'write', available: boolean) => {
    if (filterMode === 'readonly_available') return access === 'read' && available
    if (filterMode === 'available') return available
    return true
  }
  const visiblePresets = (catalog?.presets ?? []).filter(row => matchesFilter(row.access, row.available))
  const visibleCustomAgents = customAgents.filter(agent => {
    const access = agent.source?.access_mode_ceiling ?? 'write'
    const available = Boolean(agent.head?.enabled && agent.published_version && !agent.revoked)
    return matchesFilter(access, available)
  })
  const readonlyAvailableNames = [
    ...(catalog?.presets ?? []).filter(r => r.access === 'read' && r.available).map(r => formatAgentPresetDisplay(r).title),
    ...customAgents
      .filter(a => a.source?.access_mode_ceiling === 'read' && a.head?.enabled && a.published_version && !a.revoked)
      .map(a => a.source?.name ?? a.definition_id),
  ]

  const openCustomForm = (next: AgentPrefill | null) => {
    if (formOpen && customDirty) {
      setPendingPrefill(next)
      return
    }
    setPrefill(next)
    setFormOpen(true)
  }

  return (
    <section className="agent-presets-panel" aria-label="Agent 预设与自定义">
      {workspaceName && (
        <p role="status" className="agent-scope-note">
          应用于项目 {workspaceName}（仅影响本项目后续使用预设或自定义 Agent 的运行）
        </p>
      )}
      {error && (
        <p role="alert" className="text-failed">
          {error}
        </p>
      )}
      {notice && <p role="status">{notice}</p>}
      {catalog === null && !error && (
        <p role="status" className="agent-scope-note">
          正在读取 Agent 目录…
        </p>
      )}
      {connection !== 'live' && (
        <p role="status" className="text-blocked">
          连接中断；显示最近一次目录状态。
        </p>
      )}

      {catalog && (
        <div className="flex flex-wrap items-center justify-between gap-2" role="region" aria-label="助手筛选">
          <div className="flex flex-wrap gap-2" role="group" aria-label="按权限与可用状态筛选">
            {([
              ['all', '全部助手'],
              ['readonly_available', '可用只读助手'],
              ['available', '仅看可用'],
            ] as const).map(([key, label]) => (
              <button
                key={key}
                type="button"
                className="editor-button"
                aria-pressed={filterMode === key}
                onClick={() => setFilterMode(key)}
              >
                {label}
              </button>
            ))}
          </div>
          <span className="agent-scope-note">
            可用只读：{readonlyAvailableNames.length > 0 ? readonlyAvailableNames.join('、') : '暂无'}
          </span>
        </div>
      )}

      <h3 className="agent-section-title">内置预设</h3>
      {visiblePresets.map((row) => {
        const edit = edits[row.definition_id] ?? { model: '', effort: '' }
        const display = formatAgentPresetDisplay(row)
        const dirtyRow = presetRowDirty(row)
        const effectiveModelText =
          row.preference_source === 'preset_preference' && row.preference?.model
            ? `${row.preference.model.provider_id} / ${row.preference.model.model_id}（预设偏好）`
            : '继承会话设置'
        return (
          <article key={row.definition_id} className="agent-preset-card">
            <div className="agent-preset-head">
              <strong>{display.title}</strong>
              <span className="agent-chip">{row.access === 'read' ? '只读' : '可写'}</span>
              <span className={row.available ? 'text-completed' : 'text-blocked'}>
                {row.available ? '可用' : '未启用'}
              </span>
              {dirtyRow && <span className="text-blocked">有未保存修改</span>}
            </div>
            <p className="agent-preset-desc">{display.description}</p>
            <p className="agent-preset-meta">有效模型：{effectiveModelText}</p>

            <details className="agent-tech-details">
              <summary>技术标识</summary>
              <div className="agent-tech-row">
                <span className="font-mono">
                  {row.definition_id} · role: {row.role}
                </span>
                <CopyButton text={row.definition_id} label="复制技术 ID" />
              </div>
            </details>

            <div className="u2-grid">
              <label>
                模型偏好
                <select
                  aria-label={`${display.title} 模型偏好`}
                  className="editor-input"
                  value={edit.model}
                  disabled={busy}
                  onChange={(event) =>
                    setEdits((current) => ({
                      ...current,
                      [row.definition_id]: { ...edit, model: event.target.value },
                    }))
                  }
                >
                  <option value="">继承会话设置</option>
                  {modelOptions.map((option) => (
                    <option key={option.value} value={option.value}>
                      {option.label}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                思考程度
                <select
                  aria-label={`${display.title} 思考程度`}
                  className="editor-input"
                  value={edit.effort}
                  disabled={busy}
                  onChange={(event) =>
                    setEdits((current) => ({
                      ...current,
                      [row.definition_id]: { ...edit, effort: event.target.value },
                    }))
                  }
                >
                  {EFFORT_OPTIONS.map((option) => (
                    <option key={option.value} value={option.value}>
                      {option.label}
                    </option>
                  ))}
                </select>
              </label>
            </div>
            <div className="agent-preset-actions">
              <button
                type="button"
                className="editor-button border-accent text-accent"
                disabled={busy}
                onClick={() => void savePreset(row.definition_id)}
              >
                保存偏好
              </button>
              <button
                type="button"
                className="editor-button"
                disabled={busy}
                onClick={() => openCustomForm(presetPrefill(row))}
              >
                复制为自定义
              </button>
            </div>
          </article>
        )
      })}
      {catalog && visiblePresets.length === 0 && (
        <p className="agent-scope-note">当前筛选条件下没有内置预设。</p>
      )}

      <div className="agent-preset-head">
        <h3 className="agent-section-title">自定义 Agent</h3>
        <button
          type="button"
          className="editor-button"
          disabled={busy}
          onClick={() => openCustomForm(null)}
        >
          {formOpen && prefill === null ? '已展开新建表单' : '＋ 新建自定义 Agent'}
        </button>
      </div>
      {visibleCustomAgents.map((agent) => (
        <article key={agent.definition_id} className="agent-preset-card">
          <div className="agent-preset-head">
            <strong>{agent.source?.name ?? agent.definition_id}</strong>
            {agent.source && (
              <span className="agent-chip">
                {agent.source.access_mode_ceiling === 'read' ? '只读' : '可写'}
              </span>
            )}
            <span
              className={
                agent.head?.enabled && agent.published_version && !agent.revoked
                  ? 'text-completed'
                  : 'text-blocked'
              }
            >
              {agent.head?.enabled && agent.published_version && !agent.revoked ? '可用' : '未启用'}
            </span>
          </div>
          <p className="agent-preset-desc">{agent.source?.description || '（无用途说明）'}</p>
          {agent.source && (
            <p className="agent-preset-meta">
              有效模型：
              {agent.source.model_selection === 'invoking_active'
                ? '继承会话设置'
                : `${agent.source.model_selection.provider_id} / ${agent.source.model_selection.model_id}（Agent 设置）`}
            </p>
          )}
          <details className="agent-tech-details">
            <summary>技术标识</summary>
            <div className="agent-tech-row">
              <span className="font-mono">{agent.definition_id}</span>
              <CopyButton text={agent.definition_id} label="复制技术 ID" />
            </div>
          </details>
          <div className="agent-preset-actions">
            <button
              type="button"
              className="editor-button"
              onClick={() => onOpenDefinition?.(agent.definition_id)}
            >
              查看详情
            </button>
            <button
              type="button"
              className="editor-button"
              onClick={() => {
                openCustomForm(agentPrefill(agent))
                onOpenDefinition?.(agent.definition_id)
              }}
            >
              编辑基础配置
            </button>
          </div>
        </article>
      ))}
      {catalog && visibleCustomAgents.length === 0 && (
        <p className="agent-scope-note">
          {customAgents.length === 0 ? '尚未创建自定义 Agent。' : '当前筛选条件下没有自定义 Agent。'}
        </p>
      )}
      {pendingPrefill !== undefined && pendingPrefill !== null && (
        <div className="agent-preset-card" role="dialog" aria-label="确认切换自定义表单">
          <p className="agent-scope-note">当前自定义 Agent 表单有未保存内容，确定替换为新的预填内容？</p>
          <div className="agent-preset-actions">
            <button
              type="button"
              className="editor-button"
              onClick={() => {
                const next = pendingPrefill
                setPendingPrefill(null)
                setPrefill(next)
                setFormOpen(true)
              }}
            >
              放弃并替换
            </button>
            <button type="button" className="editor-button" onClick={() => setPendingPrefill(null)}>
              留在此表单
            </button>
          </div>
        </div>
      )}
      {formOpen && (
        <CustomAgentForm
          client={client}
          providers={providers}
          tools={tools}
          prefill={prefill}
          sourceRevision={sourceRevision}
          busy={busy}
          setBusy={setBusy}
          onSaved={async (message) => {
            setNotice(message)
            setPrefill(null)
            setFormOpen(false)
            setCustomDirty(false)
            await load()
          }}
          onCancel={() => {
            setPrefill(null)
            setFormOpen(false)
            setCustomDirty(false)
          }}
          onError={(message) => setError(message)}
          onDirtyChange={setCustomDirty}
        />
      )}
    </section>
  )
}

function CustomAgentForm({
  client,
  providers,
  tools,
  prefill,
  sourceRevision,
  busy,
  setBusy,
  onSaved,
  onCancel,
  onError,
  onDirtyChange,
}: {
  client: ApiClient
  providers: ProviderCatalogWire[]
  /** Document-level desired-source revision for the OCC write. */
  sourceRevision: number
  tools: ToolCatalogWire[]
  prefill: AgentPrefill | null
  busy: boolean
  setBusy: (value: boolean) => void
  onSaved: (message: string) => Promise<void> | void
  onCancel: () => void
  onError: (message: string) => void
  onDirtyChange?: (dirty: boolean) => void
}) {
  const [name, setName] = useState('')
  const [purpose, setPurpose] = useState('')
  const [prompt, setPrompt] = useState('')
  const [allTools, setAllTools] = useState(true)
  const [selectedTools, setSelectedTools] = useState<string[]>([])
  const [model, setModel] = useState('')
  const [effort, setEffort] = useState('')

  useEffect(() => {
    if (prefill === null) return
    setName(prefill.name)
    setPurpose(prefill.purpose)
    setPrompt(prefill.prompt)
    setAllTools(prefill.tools === 'all')
    setSelectedTools(prefill.selected)
    setModel(prefill.model)
    setEffort(prefill.effort)
  }, [prefill])

  const baseline = prefill ?? EMPTY_AGENT_FORM
  const [replaceTools, setReplaceTools] = useState(false)
  useEffect(() => setReplaceTools(false), [prefill])
  const keepTools = Boolean(baseline.definitionId) && !replaceTools
  const promptBytes = new TextEncoder().encode(prompt.normalize('NFC')).length
  const promptInvalid = !prompt.trim() || promptBytes > 8192
  const isDirty =
    replaceTools ||
    name !== baseline.name ||
    purpose !== baseline.purpose ||
    prompt !== baseline.prompt ||
    allTools !== (baseline.tools === 'all') ||
    JSON.stringify(selectedTools) !== JSON.stringify(baseline.selected) ||
    model !== baseline.model ||
    effort !== baseline.effort

  useEffect(() => {
    onDirtyChange?.(isDirty)
  }, [isDirty, onDirtyChange])

  const modelOptions = providers.flatMap((provider) =>
    provider.models.map((item) => ({
      value: `${provider.provider_id}/${item.model_id}`,
      label: `${provider.provider_id} / ${item.model_id}${item.active ? '（全局默认）' : ''}`,
    })),
  )

  const save = async () => {
    if (!name.trim()) {
      onError('请填写名称。')
      return
    }
    if (promptInvalid) return
    if (!keepTools && !allTools && selectedTools.length === 0) {
      onError('自选工具时至少选择一个工具。')
      return
    }
    setBusy(true)
    onError('')
    try {
      const modelRef = parseModelRef(model)
      const generation = effortChoice(effort)
      const value = await client.quickSaveAgent({
        command_id: commandId('agent_quick_save'),
        name: name.trim(),
        purpose,
        prompt,
        ...(baseline.definitionId ? {base_definition_id: baseline.definitionId, save_as: name.trim() !== baseline.name} : {}),
        ...(keepTools ? {} : {tools: allTools ? 'all' as const : selectedTools}),
        ...(model !== baseline.model ? {model: modelRef} : {}),
        ...(effort !== baseline.effort ? {generation} : {}),
        expected_source_revision: baseline.sourceRevision ?? sourceRevision,
        expected_head_revision: name.trim() === baseline.name ? baseline.expected_head_revision : 0,
      })
      setName('')
      setPurpose('')
      setPrompt('')
      setAllTools(true)
      setSelectedTools([])
      setModel('')
      setEffort('')
      await onSaved(`已保存并可用：${value.definition_id}。`)
    } catch (e) {
      onError((e as Error).message)
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="agent-preset-card">
      <div className="agent-preset-head">
        <strong>{prefill ? '编辑或另存自定义 Agent' : '新建自定义 Agent'}</strong>
        {isDirty && <span className="text-blocked">有未保存修改</span>}
      </div>
      <label className="mt-2">
        名称（改名会创建新的自定义 Agent）
        <input
          aria-label="自定义 Agent 名称"
          className="editor-input"
          value={name}
          maxLength={128}
          onChange={(event) => setName(event.target.value)}
        />
      </label>
      <label className="mt-2">
        用途
        <input
          aria-label="自定义 Agent 用途"
          className="editor-input"
          value={purpose}
          maxLength={2048}
          onChange={(event) => setPurpose(event.target.value)}
        />
      </label>
      <label className="mt-2">
        提示词（必填，{promptBytes}/8192 UTF-8 字节）
        {prefill && !baseline.definitionId && <span>仅复制名称、用途和工具范围，请填写自己的提示词。</span>}
        {promptBytes > 8192 && <span role="alert">提示词超出字节上限。</span>}
        <textarea
          aria-label="自定义 Agent 提示词"
          className="editor-input min-h-16"
          value={prompt}
          onChange={(event) => setPrompt(event.target.value)}
        />
      </label>
      <fieldset className="mt-2 text-secondary">
        <legend>工具</legend>
        {baseline.definitionId && <label><input type="checkbox" checked={replaceTools}
          onChange={(event) => setReplaceTools(event.target.checked)} />
          替换原工具策略和权限上限（默认保留全部必需、可选、禁止规则）
        </label>}
        {!keepTools && <>
        <label className="capability-checkbox">
          <input
            type="checkbox"
            checked={allTools}
            onChange={(event) => setAllTools(event.target.checked)}
          />
          全部可用工具（运行时仍按任务审批收窄）
        </label>
        {!allTools && (
          <div className="mt-2 flex flex-wrap gap-2">
            {tools.map((tool) => (
              <label key={tool.name} className="capability-checkbox">
                <input
                  type="checkbox"
                  aria-label={`工具 ${tool.name}`}
                  checked={selectedTools.includes(tool.name)}
                  onChange={(event) =>
                    setSelectedTools((current) =>
                      event.target.checked
                        ? [...current, tool.name]
                        : current.filter((item) => item !== tool.name),
                    )
                  }
                />
                {tool.name}
              </label>
            ))}
            {selectedTools.length === 0 && (
              <span className="text-failed">自选时至少选择一个工具。</span>
            )}
          </div>
        )}
        </>}
      </fieldset>
      <div className="u2-grid mt-2">
        <label>
          模型
          <select
            aria-label="自定义 Agent 模型"
            className="editor-input"
            value={model}
            onChange={(event) => setModel(event.target.value)}
          >
            <option value="">继承会话设置</option>
            {modelOptions.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </select>
        </label>
        <label>
          思考程度
          <select
            aria-label="自定义 Agent 思考程度"
            className="editor-input"
            value={effort}
            onChange={(event) => setEffort(event.target.value)}
          >
            {EFFORT_OPTIONS.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </select>
        </label>
      </div>
      <div className="agent-preset-actions">
        <button
          type="button"
          className="editor-button border-accent text-accent"
          disabled={busy || !name.trim() || promptInvalid}
          onClick={() => void save()}
        >
          {busy ? '保存中…' : '保存并启用'}
        </button>
        <button type="button" className="editor-button" disabled={busy} onClick={onCancel}>
          取消
        </button>
      </div>
    </div>
  )
}
