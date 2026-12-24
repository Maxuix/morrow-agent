import { DefinitionLifecycle } from './DefinitionLifecycle'
import { useEffect, useMemo, useState } from 'react'
import type { ApiClient } from '../api/client'
import type {
  AgentDefinitionSourceWire,
  AgentDefinitionViewWire,
  ProviderCatalogWire,
  SkillCatalogWire,
  ToolCatalogWire,
} from '../api/types'
import { agentCopyProvenance, commandId, structuralDiff } from './lib/editor'
import { formatAgentPresetDisplay } from './lib/presets'

const TOOL_REQUIREMENT_LABELS: Record<'required' | 'optional' | 'forbidden', string> = {
  required: '必须',
  optional: '可选',
  forbidden: '禁止',
}

function modelSelectionLabel(selection: AgentDefinitionSourceWire['model_selection']): string {
  return selection === 'invoking_active'
    ? '继承当前模型'
    : `${selection.provider_id} / ${selection.model_id}`
}

export function summarizeAgentDiff(
  baseSource: AgentDefinitionSourceWire | null,
  nextSource: AgentDefinitionSourceWire,
  selected: AgentDefinitionViewWire,
): {
  permissions: string[]
  model: string[]
  affected: string[]
} {
  const permissions: string[] = []
  const model: string[] = []
  const affected: string[] = []

  if (!baseSource) {
    permissions.push(
      nextSource.access_mode_ceiling === 'write'
        ? '首次发布为可写（读写）权限上限'
        : '首次发布为只读权限上限',
    )
    const grantedTools = nextSource.tool_requirements
      .filter(item => item.requirement !== 'forbidden')
      .map(item => `${item.name}(${TOOL_REQUIREMENT_LABELS[item.requirement]})`)
    if (grantedTools.length > 0) permissions.push(`声明可用工具：${grantedTools.join('、')}`)
    if (nextSource.skill_version_ids.length > 0) permissions.push(`绑定技能：${nextSource.skill_version_ids.length} 项`)
    model.push(`使用模型：${modelSelectionLabel(nextSource.model_selection)}`)
  } else {
    if (baseSource.access_mode_ceiling !== nextSource.access_mode_ceiling) {
      permissions.push(
        nextSource.access_mode_ceiling === 'write'
          ? '权限扩大：只读 → 可写（读写）'
          : '权限收窄：可写 → 只读',
      )
    }
    const prevTools = new Map(baseSource.tool_requirements.map(item => [item.name, item.requirement]))
    const addedTools = nextSource.tool_requirements
      .filter(item => item.requirement !== 'forbidden' && prevTools.get(item.name) !== item.requirement)
      .map(item => `${item.name}(${TOOL_REQUIREMENT_LABELS[item.requirement]})`)
    if (addedTools.length > 0) permissions.push(`工具权限变更：${addedTools.join('、')}`)
    const prevSkills = new Set(baseSource.skill_version_ids)
    const addedSkills = nextSource.skill_version_ids.filter(id => !prevSkills.has(id))
    if (addedSkills.length > 0) permissions.push(`新增技能引用：${addedSkills.length} 项`)
    if (permissions.length === 0) permissions.push('无新增权限')

    const prevModel = modelSelectionLabel(baseSource.model_selection)
    const nextModel = modelSelectionLabel(nextSource.model_selection)
    if (prevModel !== nextModel) {
      model.push(`模型变化：${prevModel} → ${nextModel}`)
    }
    if (baseSource.max_agent_generation_requests !== nextSource.max_agent_generation_requests) {
      model.push(
        `请求上限：${baseSource.max_agent_generation_requests ?? '不限'} → ${nextSource.max_agent_generation_requests ?? '不限'}`,
      )
    }
    if (model.length === 0) model.push('无模型变化')
  }

  if (selected.revoked) {
    affected.push('当前已撤销：不可被新任务选用')
  } else if (selected.head?.enabled) {
    affected.push('已启用的本项目对话与工作流节点后续选用该助手时生效；运行中任务保持旧快照')
  } else {
    affected.push('当前未启用：发布仅更新新版本，需启用后才会影响新对话或工作流节点')
  }
  if (nextSource.derived_from_definition_id) {
    affected.push(`派生来源：${nextSource.derived_from_definition_id}`)
  }

  return { permissions, model, affected }
}

export function AgentInspector({
  client,
  definitions,
  selected,
  providers,
  skills,
  tools,
  onRefresh,
  onManageTools,
  onDirtyChange,
}: {
  client: ApiClient
  definitions: AgentDefinitionViewWire[]
  selected: AgentDefinitionViewWire | null
  providers: ProviderCatalogWire[]
  skills: SkillCatalogWire[]
  tools: ToolCatalogWire[]
  onRefresh: (definitionId?: string) => Promise<void>
  onManageTools?: () => void
  onDirtyChange?: (dirty: boolean) => void
}) {
  const [source, setSource] = useState<AgentDefinitionSourceWire | null>(null)
  const [cloneId, setCloneId] = useState('')
  const [copying, setCopying] = useState(false)
  const [editing, setEditing] = useState(false)
  const [baseSource, setBaseSource] = useState<AgentDefinitionSourceWire | null>(null)
  const [baseline, setBaseline] = useState<AgentDefinitionSourceWire | null>(null)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState<string | null>(null)

  useEffect(() => {
    setEditing(false)
    setCopying(false)
    setMessage(null)
    if (selected?.source === null || selected === null) {
      setSource(null)
      setBaseSource(null)
      setBaseline(null)
      setCloneId('')
      return
    }
    setCloneId('')
    const next = structuredClone(selected.source)
    setSource(next)
    setBaseline(structuredClone(next))
    setBaseSource(selected.published_version?.source ?? null)
    const parentId = selected.source.derived_from_version_id
    if (selected.origin !== 'builtin' && parentId !== null) {
      client
        .getAgentVersion(parentId)
        .then((version) => setBaseSource(version.source))
        .catch(() => setBaseSource(selected.published_version?.source ?? null))
    }
  }, [client, selected])

  const diff = useMemo(() => structuralDiff(baseSource, source), [baseSource, source])
  const dirty = Boolean(
    source !== null && baseline !== null && JSON.stringify(source) !== JSON.stringify(baseline),
  )
  useEffect(() => {
    onDirtyChange?.(dirty)
  }, [dirty, onDirtyChange])

  if (selected === null || source === null) {
    return <p className="agent-scope-note">未选择 Agent 定义</p>
  }

  const currentSource = source
  const currentSelected = selected
  const cloning = copying
  const isBuiltin = selected.origin === 'builtin'
  const currentSourceRevision = Math.max(
    0,
    ...definitions.map((item) => item.source_revision ?? 0),
  )
  const modelValue =
    source.model_selection === 'invoking_active'
      ? 'invoking_active'
      : `${source.model_selection.provider_id}/${source.model_selection.model_id}`
  const groupedDiff = summarizeAgentDiff(baseSource, source, selected)

  const draftStatusText = isBuiltin
    ? '内置只读模板（可复制为新定义）'
    : selected.desired_ahead_of_published
      ? '草稿领先于已发布版本（需发布后对外生效）'
      : '草稿与已发布版本一致'
  const publishStatusText = isBuiltin
    ? '内置随系统提供'
    : selected.published_version
      ? `已发布 v${selected.published_version.version}`
      : '尚未发布版本'
  const enableStatusText = isBuiltin
    ? '通过内置预设目录控制启用'
    : selected.revoked
      ? '已撤销（不可被选用）'
      : selected.head?.enabled
        ? '已启用（保存即可用）'
        : '未启用（需启用后才可被选用）'

  async function save() {
    setBusy(true)
    setMessage(null)
    try {
      const target: AgentDefinitionSourceWire = cloning
        ? {
            ...currentSource,
            definition_id: cloneId,
          }
        : currentSource
      const value = cloning
        ? await client.createAgentDefinition(
            target,
            currentSourceRevision,
            commandId('agent_create'),
          )
        : await client.updateAgentDefinition(
            target.definition_id,
            target,
            currentSelected.source_revision ?? currentSourceRevision,
            commandId('agent_update'),
          )
      setMessage('草稿已保存。')
      await onRefresh(value.definition_id)
    } catch (error) {
      setMessage(error instanceof Error ? error.message : '保存失败')
    } finally {
      setBusy(false)
    }
  }

  async function publish() {
    if (cloning) return
    setBusy(true)
    setMessage(null)
    try {
      await client.publishAgentDefinition(
        currentSource.definition_id,
        currentSelected.head?.row_version ?? 0,
        commandId('agent_publish'),
      )
      setMessage('版本已发布。')
      await onRefresh(currentSource.definition_id)
    } catch (error) {
      setMessage(error instanceof Error ? error.message : '发布失败')
    } finally {
      setBusy(false)
    }
  }

  function beginCopy() {
    const baseId = currentSelected.definition_id.replace(/^builtin_/, '')
    const baseTitle = currentSelected.origin === 'builtin'
      ? formatAgentPresetDisplay({
          definition_id: currentSelected.definition_id,
          name: currentSource.name,
          description: currentSource.description,
        }).title
      : currentSource.name
    const nextId = `${baseId}_copy`
    setCopying(true)
    setEditing(true)
    setCloneId(nextId)
    const next = {
      ...structuredClone(currentSource),
      definition_id: nextId,
      name: `${baseTitle} 副本`,
      ...agentCopyProvenance(currentSelected),
    }
    setSource(next)
    setBaseline(structuredClone(next))
    setBaseSource(currentSource)
  }

  function cancelEdit() {
    setCopying(false)
    setEditing(false)
    setCloneId('')
    if (currentSelected.source) {
      const reset = structuredClone(currentSelected.source)
      setSource(reset)
      setBaseline(structuredClone(reset))
    }
  }

  const displayName = isBuiltin
    ? formatAgentPresetDisplay({
        definition_id: selected.definition_id,
        name: source.name,
        description: source.description,
      }).title
    : source.name

  return (
    <div className="agent-inspector-layout">
      <section className="agent-inspector-main">
        <div className="agent-preset-head">
          <h3 className="agent-inspector-title">{displayName}</h3>
          <span className="agent-chip">
            {source.access_mode_ceiling === 'read' ? '只读' : '可写'}
          </span>
          <span className="agent-chip">
            {cloning
              ? '复制为用户定义'
              : isBuiltin
                ? '内置只读'
                : `用户定义 · v${selected.published_version?.version ?? '未发布'}`}
          </span>
          {dirty && <span className="text-blocked">有未保存草稿修改</span>}
        </div>

        <dl className="asset-fields mt-2">
          <div className="asset-field"><dt>草稿状态</dt><dd>{draftStatusText}</dd></div>
          <div className="asset-field"><dt>发布状态</dt><dd>{publishStatusText}</dd></div>
          <div className="asset-field"><dt>启用状态</dt><dd>{enableStatusText}</dd></div>
        </dl>

        {!editing && !cloning && (
          <div className="mt-3 space-y-2" aria-label="Agent 定义只读详情">
            <p className="agent-preset-desc">{source.description || '（无用途说明）'}</p>
            <dl className="asset-fields">
              <div className="asset-field"><dt>权限上限</dt><dd>{source.access_mode_ceiling === 'read' ? '只读' : '可写'}</dd></div>
              <div className="asset-field"><dt>模型设置</dt><dd>{modelSelectionLabel(source.model_selection)}</dd></div>
              <div className="asset-field"><dt>请求上限</dt><dd>{source.max_agent_generation_requests ?? '不限'}</dd></div>
              <div className="asset-field"><dt>绑定技能</dt><dd>{source.skill_version_ids.length ? `${source.skill_version_ids.length} 项` : '无'}</dd></div>
              <div className="asset-field"><dt>工具策略</dt><dd>{source.tool_requirements.length ? source.tool_requirements.map(t => `${t.name}(${TOOL_REQUIREMENT_LABELS[t.requirement]})`).join('、') : '未限制'}</dd></div>
            </dl>
            <details className="agent-tech-details">
              <summary>角色提示词与技术标识</summary>
              <p className="font-mono text-xs text-secondary">{source.definition_id}</p>
              <p className="mt-1 whitespace-pre-wrap text-xs">{source.role_prompt || '（空）'}</p>
            </details>
          </div>
        )}

        <div className="mt-3">
          <DefinitionLifecycle
            key={selected.definition_id}
            client={client}
            kind="agent"
            id={selected.definition_id}
            revision={selected.head?.row_version ?? 0}
            enabled={selected.head?.enabled ?? false}
            version={selected.published_version?.version_id ?? null}
            readOnly={selected.origin === 'builtin' || selected.revoked}
            onRefresh={() => onRefresh(selected.definition_id)}
          />
        </div>

        {(editing || cloning) && (
          <>
            <div className="u2-grid mt-3">
              <Field label="定义标识（definition_id）">
                <input
                  className="editor-input font-mono"
                  disabled={!cloning}
                  value={cloning ? cloneId : source.definition_id}
                  onChange={(event) => {
                    setCloneId(event.target.value)
                    setSource({ ...source, definition_id: event.target.value })
                  }}
                />
              </Field>
              <Field label="名称">
                <input
                  className="editor-input"
                  value={source.name}
                  onChange={(event) => setSource({ ...source, name: event.target.value })}
                />
              </Field>
            </div>
            <Field label="描述" className="mt-3">
              <textarea
                className="editor-input min-h-16 resize-y"
                value={source.description}
                onChange={(event) => setSource({ ...source, description: event.target.value })}
              />
            </Field>
            <Field label="角色提示词" className="mt-3">
              <textarea
                className="editor-input min-h-40 resize-y font-mono"
                value={source.role_prompt}
                onChange={(event) => setSource({ ...source, role_prompt: event.target.value })}
              />
            </Field>
            <div className="u2-grid mt-3">
              <Field label="模型选择">
                <select
                  className="editor-input"
                  value={modelValue}
                  onChange={(event) => {
                    const [provider_id, model_id] = event.target.value.split('/')
                    setSource({
                      ...source,
                      model_selection:
                        event.target.value === 'invoking_active'
                          ? 'invoking_active'
                          : { provider_id, model_id },
                    })
                  }}
                >
                  <option value="invoking_active">继承当前模型</option>
                  {providers.flatMap((provider) =>
                    provider.models.map((model) => (
                      <option
                        key={`${provider.provider_id}/${model.model_id}`}
                        value={`${provider.provider_id}/${model.model_id}`}
                      >
                        {provider.provider_id} / {model.model_id}
                      </option>
                    )),
                  )}
                </select>
              </Field>
              <Field label="权限上限">
                <select
                  className="editor-input"
                  value={source.access_mode_ceiling}
                  onChange={(event) =>
                    setSource({
                      ...source,
                      access_mode_ceiling: event.target.value as 'read' | 'write',
                    })
                  }
                >
                  <option value="read">只读</option>
                  <option value="write">读写</option>
                </select>
              </Field>
              <Field label="请求上限（可空）">
                <input
                  className="editor-input"
                  type="number"
                  min={1}
                  value={source.max_agent_generation_requests ?? ''}
                  onChange={(event) =>
                    setSource({
                      ...source,
                      max_agent_generation_requests:
                        event.target.value === '' ? null : Number(event.target.value),
                    })
                  }
                />
              </Field>
            </div>
            <section className="agent-preset-card">
              <div className="agent-preset-head">
                <h4 className="agent-subsection-title">技能</h4>
                {onManageTools && (
                  <button type="button" className="editor-button" onClick={onManageTools}>
                    管理工具
                  </button>
                )}
              </div>
              <div className="u2-grid mt-2">
                {skills.map((skill) => {
                  const version =
                    skill.versions.find((item) => item.version_id === skill.binding?.pinned_version_id) ??
                    skill.versions.at(-1)
                  if (version === undefined) return null
                  const checked = source.skill_version_ids.includes(version.version_id)
                  const available =
                    skill.availability === 'available' && skill.binding?.enabled === true
                  return (
                    <label key={skill.skill_id} className="capability-checkbox">
                      <input
                        type="checkbox"
                        disabled={!available}
                        checked={checked}
                        onChange={() =>
                          setSource({
                            ...source,
                            skill_version_ids: checked
                              ? source.skill_version_ids.filter((id) => id !== version.version_id)
                              : [...source.skill_version_ids, version.version_id],
                          })
                        }
                      />
                      <span>{skill.name}</span>
                      {!available && <span className="text-failed">不可用</span>}
                    </label>
                  )
                })}
              </div>
            </section>
            <section className="agent-preset-card">
              <h4 className="agent-subsection-title">工具与能力策略</h4>
              <div className="u2-grid mt-2">
                {tools.map((tool) => {
                  const current =
                    source.tool_requirements.find((item) => item.name === tool.name)?.requirement ??
                    'absent'
                  return (
                    <label key={tool.name} className="agent-tool-policy-row">
                      <span title={tool.description}>{tool.name}</span>
                      <select
                        className="editor-input"
                        value={current}
                        onChange={(event) =>
                          setSource({
                            ...source,
                            tool_requirements: [
                              ...source.tool_requirements.filter((item) => item.name !== tool.name),
                              ...(event.target.value === 'absent'
                                ? []
                                : [
                                    {
                                      name: tool.name,
                                      requirement: event.target.value as
                                        | 'required'
                                        | 'optional'
                                        | 'forbidden',
                                    },
                                  ]),
                            ],
                          })
                        }
                      >
                        <option value="absent">未声明</option>
                        <option value="optional">{TOOL_REQUIREMENT_LABELS.optional}</option>
                        <option value="required">{TOOL_REQUIREMENT_LABELS.required}</option>
                        <option value="forbidden">{TOOL_REQUIREMENT_LABELS.forbidden}</option>
                      </select>
                    </label>
                  )
                })}
              </div>
            </section>
          </>
        )}

        <div className="agent-preset-actions">
          {!editing && !isBuiltin && !selected.revoked && (
            <button type="button" className="editor-button" disabled={busy} onClick={() => setEditing(true)}>
              进入编辑
            </button>
          )}
          {!cloning && (
            <button type="button" className="editor-button" disabled={busy} onClick={beginCopy}>
              复制为新定义
            </button>
          )}
          {(editing || cloning) && (
            <>
              <button
                type="button"
                className="editor-button"
                disabled={busy || (cloning && cloneId === '')}
                onClick={() => void save()}
              >
                {cloning ? '创建用户副本' : '保存定义草稿'}
              </button>
              <button type="button" className="editor-button" disabled={busy} onClick={cancelEdit}>
                取消编辑
              </button>
            </>
          )}
          {!cloning && !isBuiltin && (
            <button
              type="button"
              className="editor-button border-accent text-accent"
              disabled={busy || !selected.desired_ahead_of_published}
              onClick={() => void publish()}
            >
              发布版本
            </button>
          )}
          {message !== null && (
            <span role="status" className="self-center text-secondary">
              {message}
            </span>
          )}
        </div>
      </section>
      <aside className="agent-inspector-diff" aria-label="版本差异">
        <h4 className="agent-subsection-title">发布前差异摘要</h4>
        <p className="agent-scope-note">
          {source.derived_from_version_id !== null
            ? `派生自 ${source.derived_from_version_id}`
            : '相对当前已发布版本'}
        </p>
        <dl className="asset-fields mt-2">
          <div className="asset-field"><dt>新增权限</dt><dd>{groupedDiff.permissions.join('；')}</dd></div>
          <div className="asset-field"><dt>模型变化</dt><dd>{groupedDiff.model.join('；')}</dd></div>
          <div className="asset-field"><dt>受影响使用方</dt><dd>{groupedDiff.affected.join('；')}</dd></div>
        </dl>
        {diff.length === 0 ? (
          <p className="agent-scope-note mt-3">无结构字段差异。</p>
        ) : (
          <details className="mt-3">
            <summary className="text-xs text-secondary">全部字段差异（{diff.length} 项）</summary>
            <ul className="mt-2 flex flex-col gap-2">
              {diff.map((line) => (
                <li
                  key={line.path}
                  className="rounded-[8px] border border-subtle p-2 font-mono text-xs"
                >
                  <div className="text-secondary">{line.path}</div>
                  <div className="mt-1 text-failed">− {line.before}</div>
                  <div className="text-completed">+ {line.after}</div>
                </li>
              ))}
            </ul>
          </details>
        )}
      </aside>
    </div>
  )
}

function Field({
  label,
  children,
  className = '',
}: {
  label: string
  children: React.ReactNode
  className?: string
}) {
  return (
    <label className={className}>
      <span>{label}</span>
      {children}
    </label>
  )
}
