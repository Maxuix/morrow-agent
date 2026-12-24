import { useState } from 'react'
import type { ApiClient } from '../api/client'
import type {
  AgentDefinitionViewWire,
  GraphPlanningRequestWire,
  ModelRefWire,
  PlannerMetadataWire,
  TaskGraphDraftWire,
  WorkflowDraftViewWire,
} from '../api/types'
import { commandId, draftId } from './lib/editor'
import {
  ORCHESTRATION_SCOPE_LABELS,
  plannerRiskLabel,
  plannerStartingPointLabel,
  planningTaskTypeLabel,
} from './lib/presets'
import { OrchestrationSettings } from './OrchestrationSettings'
import { safeUiText } from './editor/diagnostics'
import { buildStepDisplayModels } from './editor/display'

function lines(value: string): string[] {
  return [...new Set(value.split(/[\n,，]/).map((line) => line.trim()).filter(Boolean))]
}

export function optionalRequestCap(value: string): number | null {
  if (value.trim() === '') return null
  const cap = Number(value)
  if (!Number.isSafeInteger(cap) || cap < 1) throw new Error('请求上限必须是正整数，或留空。')
  return cap
}

export function plannerApprovalText(reason: 'approval_only' | 'user_policy'): string {
  if (reason === 'user_policy') return '当前策略允许自动运行。发布模板后可单独启动运行，策略变更后需重新确认。'
  return '当前策略要求每次确认。请检查并发布模板，再启动运行。'
}

export function TemplateDraftGenerator({
  client,
  definitionId,
  defaultName = '新建工作流',
  activeModel = null,
  agents = [],
  onDraft,
  hidePolicy = false,
}: {
  client: ApiClient
  definitionId: string
  defaultName?: string
  activeModel?: ModelRefWire | null
  agents?: AgentDefinitionViewWire[]
  onDraft: (draft: WorkflowDraftViewWire) => void
  hidePolicy?: boolean
}) {
  const [templateName, setTemplateName] = useState(defaultName)
  const [objective, setObjective] = useState('')
  const [scope, setScope] = useState('')
  const [constraints, setConstraints] = useState('')
  const [roles, setRoles] = useState('')
  const [excluded, setExcluded] = useState('')
  const [cap, setCap] = useState('')
  const [model, setModel] = useState(true)
  const [scout, setScout] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [result, setResult] = useState<TaskGraphDraftWire | null>(null)
  const [pending, setPending] = useState<{ key: string; request: GraphPlanningRequestWire; command: string } | null>(null)

  const trimmedName = templateName.trim()
  const scopeList = lines(scope)
  const constraintList = lines(constraints)
  const requestedRoleList = lines(roles)
  const excludedRoleList = lines(excluded)
  const modelLabel = activeModel ? `${activeModel.provider_id}/${activeModel.model_id}` : '当前默认模型分类'

  async function generate() {
    setError(null)
    setBusy(true)
    try {
      const limit = optionalRequestCap(cap)
      const facts = {
        workflow_definition_id: definitionId, name: trimmedName,
        task: { objective, scope: scopeList, constraints: constraintList, source_refs: [] },
        requested_roles: requestedRoleList, excluded_roles: excludedRoleList,
        budget: limit === null ? null : {
          max_agent_generation_requests: limit, default_node_max_agent_generation_requests: null,
          admission_timeout_seconds: null, max_concurrency: 1,
        },
        use_model: model, scout,
      }
      const key = JSON.stringify(facts)
      // Keep identity after a lost response; Core reopens the saved Draft on retry.
      const next = pending?.key === key ? pending : {
        key, request: { ...facts, draft_id: draftId() }, command: commandId('plan'),
      }
      setPending(next)
      const value = await client.planWorkflow(next.request, next.command)
      setResult(value)
    } catch (failure) {
      setError(safeUiText(failure instanceof Error ? failure.message : failure, '草稿生成失败'))
    } finally { setBusy(false) }
  }

  const previewDraft = result?.workflow_draft ?? null
  const previewSteps = previewDraft ? buildStepDisplayModels(previewDraft.draft.source, agents) : []

  return (
    <section className="workflow-task-generator" aria-label="按描述生成模板">
      <div className="rounded-[10px] border border-subtle bg-raised p-3" aria-label="生成请求与外发信息">
        <p className="workflow-path-desc">
          输入任务目标并确认模型与外发范围，先生成模板草稿预览，不会直接执行运行。
        </p>
        <label className="mt-3 block text-xs text-secondary">
          模板名称
          <input
            aria-label="生成模板名称"
            className="editor-input mt-1"
            value={templateName}
            maxLength={128}
            onChange={event => setTemplateName(event.target.value)}
          />
        </label>
        <label className="mt-3 block text-xs text-secondary">
          任务目标
          <textarea
            aria-label="任务"
            className="editor-input mt-1 min-h-24"
            value={objective}
            onChange={event => setObjective(event.target.value)}
            placeholder="例如：重构 API 与持久化模块，并独立检查恢复语义"
            maxLength={4096}
          />
        </label>
        <details className="mt-3 text-xs text-secondary">
          <summary className="cursor-pointer">范围、角色与显式限制</summary>
          <div className="u2-grid mt-2">
            <label>
              任务范围（每行一项）
              <textarea className="editor-input mt-1" value={scope} onChange={(e) => setScope(e.target.value)} />
            </label>
            <label>
              约束（每行一项）
              <textarea className="editor-input mt-1" value={constraints} onChange={(e) => setConstraints(e.target.value)} />
            </label>
            <label>
              需要的角色
              <input className="editor-input mt-1" value={roles} onChange={(e) => setRoles(e.target.value)} placeholder="reviewer, planner" />
            </label>
            <label>
              排除的角色
              <input className="editor-input mt-1" value={excluded} onChange={(e) => setExcluded(e.target.value)} placeholder="reviewer" />
            </label>
            <label>
              模板请求上限
              <input className="editor-input mt-1" type="number" min="1" step="1" value={cap} onChange={(e) => setCap(e.target.value)} placeholder="留空：无上限" />
            </label>
          </div>
        </details>
        <div className="mt-3 flex flex-col gap-2 text-xs text-secondary">
          <label className="capability-checkbox">
            <input type="checkbox" checked={model} onChange={(e) => setModel(e.target.checked)} />
            使用当前模型分类（最多一次请求 · {modelLabel}）
          </label>
          <label className="capability-checkbox">
            <input type="checkbox" checked={scout} onChange={(e) => setScout(e.target.checked)} />
            只读检查项目目录
          </label>
        </div>
        <div className="mt-3 rounded-[8px] border border-subtle bg-base p-2 text-xs text-secondary" aria-label="将发送的信息">
          <p className="font-medium text-primary">将发送的信息</p>
          <ul className="mt-1 space-y-1">
            <li>模型调用：{model ? `向 ${modelLabel} 发送任务描述与可选限制（最多 1 次请求）` : '不发送外部模型请求（仅本地规则规划）'}</li>
            <li>目录读取：{scout ? '附带项目目录只读摘要' : '不扫描项目目录'}</li>
            <li className="break-words">模板名称：{trimmedName || '（未填写）'} · 任务：{objective.trim() || '（待输入）'}</li>
            {(scopeList.length > 0 || constraintList.length > 0 || requestedRoleList.length > 0 || excludedRoleList.length > 0) && (
              <li className="break-words">
                附加条件：
                {[
                  scopeList.length > 0 ? `范围 ${scopeList.length} 项` : null,
                  constraintList.length > 0 ? `约束 ${constraintList.length} 项` : null,
                  requestedRoleList.length > 0 ? `需要角色 ${requestedRoleList.join('、')}` : null,
                  excludedRoleList.length > 0 ? `排除角色 ${excludedRoleList.join('、')}` : null,
                ].filter(Boolean).join(' · ')}
              </li>
            )}
          </ul>
        </div>
        <button
          type="button"
          className="editor-button mt-4 border-accent text-accent"
          disabled={busy || !objective.trim() || !definitionId || !trimmedName}
          onClick={() => void generate()}
        >
          {busy ? '正在生成模板草稿…' : '生成模板草稿'}
        </button>
      </div>
      {error && <p role="alert" className="mt-3 text-xs text-failed">{error}</p>}
      {result?.workflow_draft === null && (
        <div role="status" className="mt-3 rounded-[8px] border border-blocked p-3 text-xs">
          <p>需要补充信息或调整策略后才能生成。</p>
          <ul className="mt-2 space-y-1">
            {result.diagnostics.map((item) => <li key={item}>{safeUiText(item, '暂无进一步说明。')}</li>)}
          </ul>
        </div>
      )}
      {previewDraft !== null && (
        <section className="mt-3 rounded-[10px] border border-subtle bg-raised p-3 text-xs" aria-label="生成草稿预览">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h3 className="text-sm font-medium text-primary">{previewDraft.draft.source.name}</h3>
              <p className="text-secondary">已生成 {previewSteps.length} 步草稿预览，尚未运行任何任务。</p>
            </div>
            <div className="flex flex-wrap gap-2">
              <button
                type="button"
                className="editor-button border-accent text-accent"
                onClick={() => {
                  const saved = previewDraft
                  setResult(null)
                  onDraft(saved)
                }}
              >
                保存并进入编辑
              </button>
              <button
                type="button"
                className="editor-button"
                onClick={() => {
                  setResult(null)
                  setPending(null)
                }}
              >
                放弃草稿
              </button>
            </div>
          </div>
          <ol className="mt-3 space-y-1.5">
            {previewSteps.map((step, index) => {
              const rawNode = previewDraft.draft.source.nodes[index]
              return (
                <li key={step.nodeId} className="rounded-[8px] border border-subtle bg-base p-2">
                  <div className="font-medium text-primary">{index + 1}. {step.title}</div>
                  <div className="text-secondary">
                    助手：{step.agentName} · 权限：{rawNode?.access_mode === 'write' ? '可写入' : '只读'}
                  </div>
                </li>
              )
            })}
          </ol>
          {previewDraft.draft.planner && (
            <div className="mt-2">
              <PlannerExplanation metadata={previewDraft.draft.planner} edited={false} />
            </div>
          )}
        </section>
      )}
      {!hidePolicy && <OrchestrationSettings client={client} />}
    </section>
  )
}

export function PlannerExplanation({ metadata, edited }: { metadata: PlannerMetadataWire; edited: boolean }) {
  const explanation = metadata.explanation
  const cap = explanation.budget.max_agent_generation_requests
  const scopeLabel = ORCHESTRATION_SCOPE_LABELS[metadata.policy_scope] ?? safeUiText(metadata.policy_scope, '未知')
  return (
    <details className="shrink-0 border-b border-subtle px-4 py-2 text-xs" aria-label="模板草稿生成说明">
      <summary className="cursor-pointer font-medium">
        规划说明 · {explanation.mode === 'direct' ? '直接执行' : '多节点工作流'}{edited ? '（生成时说明，图已编辑）' : ''}
      </summary>
      <div className="u2-grid mt-2 text-secondary">
        <p>
          任务：{planningTaskTypeLabel(metadata.features.task_type)} · 范围 {metadata.features.number_of_areas} · 风险{' '}
          {plannerRiskLabel(metadata.features.risk_level)}
        </p>
        <p>
          起点：{plannerStartingPointLabel(explanation.starting_point)} · 策略 {scopeLabel} v{metadata.policy_revision}
        </p>
        <p>节点 {explanation.node_count} · 请求上限 {cap === null ? '无上限' : cap} · 串行执行</p>
        <p>写入节点：{explanation.writing_nodes.map(item => safeUiText(item, '未知')).join(', ') || '无'}</p>
        <p>默认节点请求上限：{explanation.budget.default_node_max_agent_generation_requests ?? '无上限'}</p>
        <p>准入超时：{explanation.budget.admission_timeout_seconds === null ? '无上限' : `${explanation.budget.admission_timeout_seconds} 秒`}</p>
        <p className="u2-grid-full">
          模型：{explanation.models.map(model => `${safeUiText(model.provider_id, '未知')}/${safeUiText(model.model_id, '未知')}`).join(', ')}
        </p>
      </div>
      <details className="agent-tech-details mt-2">
        <summary>技术标识</summary>
        <p className="font-mono">
          task_type: {metadata.features.task_type} · starting_point: {explanation.starting_point} · policy:{' '}
          {safeUiText(metadata.policy_scope, '未知')}/{safeUiText(metadata.policy_id, '未知')} v{metadata.policy_revision}
        </p>
      </details>
      <ul className="mt-2 max-h-24 space-y-1 overflow-y-auto text-secondary">
        {explanation.reasons.map(reason => <li key={reason}>{safeUiText(reason, '暂无进一步说明。')}</li>)}
      </ul>
      {metadata.diagnostics.length > 0 && (
        <p className="mt-2 text-blocked">
          {metadata.diagnostics.map(item => safeUiText(item, '暂无进一步说明。')).join('；')}
        </p>
      )}
      <p className="mt-2 text-accent">{plannerApprovalText(explanation.auto_run_reason)}</p>
    </details>
  )
}
