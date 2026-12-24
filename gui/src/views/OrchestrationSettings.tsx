import { useEffect, useState } from 'react'
import type { ApiClient } from '../api/client'
import type { OrchestrationPoliciesWire, OrchestrationPolicyWire, PlanningTaskType } from '../api/types'
import { commandId } from './lib/editor'
import { CopyButton } from './lib/markdownParts'
import {
  ORCHESTRATION_AUTO_RUN_OPTIONS,
  ORCHESTRATION_MULTI_AGENT_OPTIONS,
  ORCHESTRATION_REPLAN_OPTIONS,
  ORCHESTRATION_REVIEW_OPTIONS,
  ORCHESTRATION_SCOPE_LABELS,
  PLANNING_TASK_TYPE_OPTIONS,
} from './lib/presets'

export function defaultOrchestrationPolicy(scope: 'global' | 'workspace', matcher: PlanningTaskType | '*'): OrchestrationPolicyWire {
  return {
    policy_id: matcher === '*' ? 'default' : matcher, scope, task_matcher: matcher,
    preferred_template: null, excluded_templates: [], required_roles: [], excluded_roles: [],
    model_preferences_by_role: {}, budget_limits: null, review_requirement: 'adaptive',
    multi_agent: true, parallelism_limit: 1, auto_run_mode: 'approval_only',
    auto_replan_mode: 'approval_only', source: 'user', evidence: [], status: 'active', revision: 0,
  }
}

function policyKey(scope: 'global' | 'workspace', matcher: PlanningTaskType | '*'): string {
  return `${scope}:${matcher}`
}

function resolveSavedPolicy(
  data: OrchestrationPoliciesWire | null,
  scope: 'global' | 'workspace',
  matcher: PlanningTaskType | '*',
): OrchestrationPolicyWire | null {
  return data?.[scope].policies.find((value) => value.task_matcher === matcher && value.status === 'active') ?? null
}

function samePolicyFields(a: OrchestrationPolicyWire, b: OrchestrationPolicyWire): boolean {
  return (
    a.multi_agent === b.multi_agent &&
    a.review_requirement === b.review_requirement &&
    a.auto_run_mode === b.auto_run_mode &&
    a.auto_replan_mode === b.auto_replan_mode
  )
}

export function OrchestrationSettings({
  client,
  onDirtyChange,
}: {
  client: ApiClient
  onDirtyChange?: (dirty: boolean) => void
}) {
  const [data, setData] = useState<OrchestrationPoliciesWire | null>(null)
  const [scope, setScope] = useState<'global' | 'workspace'>('workspace')
  const [matcher, setMatcher] = useState<PlanningTaskType | '*'>('*')
  const [drafts, setDrafts] = useState<Record<string, OrchestrationPolicyWire>>({})
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState<string | null>(null)

  async function refresh() {
    try {
      const next = await client.orchestrationPolicies()
      setData(next)
      setMessage(null)
    } catch (error) {
      setMessage(error instanceof Error ? error.message : '策略加载失败')
    }
  }

  useEffect(() => {
    void refresh()
  }, [client])

  const key = policyKey(scope, matcher)
  const savedPolicy = resolveSavedPolicy(data, scope, matcher)
  const basePolicy = savedPolicy ?? defaultOrchestrationPolicy(scope, matcher)
  const policy = drafts[key] ?? basePolicy
  const isDirty = drafts[key] !== undefined && !samePolicyFields(drafts[key], basePolicy)

  const globalFallback =
    scope === 'workspace' && !savedPolicy
      ? resolveSavedPolicy(data, 'global', matcher) ?? resolveSavedPolicy(data, 'global', '*')
      : null

  const anyDirty = Object.entries(drafts).some(([entryKey, draft]) => {
    const [entryScope, entryMatcher] = entryKey.split(':') as ['global' | 'workspace', PlanningTaskType | '*']
    const saved = resolveSavedPolicy(data, entryScope, entryMatcher) ?? defaultOrchestrationPolicy(entryScope, entryMatcher)
    return !samePolicyFields(draft, saved)
  })

  useEffect(() => {
    onDirtyChange?.(anyDirty)
  }, [anyDirty, onDirtyChange])

  function updateField(patch: Partial<OrchestrationPolicyWire>) {
    const next = { ...policy, ...patch }
    setDrafts((current) => {
      if (samePolicyFields(next, basePolicy)) {
        const copy = { ...current }
        delete copy[key]
        return copy
      }
      return { ...current, [key]: next }
    })
  }

  function discardCurrent() {
    setDrafts((current) => {
      const copy = { ...current }
      delete copy[key]
      return copy
    })
  }

  async function save() {
    if (!data) return
    setBusy(true)
    setMessage(null)
    try {
      const next = await client.putOrchestrationPolicy(
        { ...policy, scope, task_matcher: matcher, source: 'user' },
        data[scope].revision,
        commandId('policy'),
      )
      setData(next)
      discardCurrent()
      setMessage(`已保存至${ORCHESTRATION_SCOPE_LABELS[scope]}策略。`)
    } catch (error) {
      setMessage(`${error instanceof Error ? error.message : '策略保存失败'}；版本冲突时请重新加载。`)
    } finally {
      setBusy(false)
    }
  }

  return (
    <details className="orchestration-settings">
      <summary className="cursor-pointer">编排策略与自动运行设置</summary>
      <p className="orchestration-scope-banner">当前项目的同类策略优先于全局策略。</p>
      <p className="orchestration-scope-status">
        当前编辑范围：{ORCHESTRATION_SCOPE_LABELS[scope]}
        {savedPolicy
          ? ` · 已保存独立策略（v${savedPolicy.revision}）`
          : globalFallback
            ? ` · 当前项目未单独设置，运行将继承全局策略（v${globalFallback.revision}）`
            : ' · 尚未在此范围单独保存，使用默认建议'}
      </p>
      {isDirty && (
        <p role="status" className="orchestration-dirty-note">
          有未保存的策略修改（仅在点击「保存策略」后写入{ORCHESTRATION_SCOPE_LABELS[scope]}）。
        </p>
      )}

      <div className="u2-grid mt-3">
        <label>
          策略范围
          <select
            aria-label="策略范围"
            className="editor-input mt-1"
            value={scope}
            onChange={(e) => setScope(e.target.value as 'global' | 'workspace')}
          >
            <option value="workspace">当前项目</option>
            <option value="global">全局</option>
          </select>
        </label>
        <label>
          任务类型
          <select
            aria-label="任务类型"
            className="editor-input mt-1"
            value={matcher}
            onChange={(e) => setMatcher(e.target.value as PlanningTaskType | '*')}
          >
            <option value="*">所有任务</option>
            {PLANNING_TASK_TYPE_OPTIONS.map((item) => (
              <option key={item.value} value={item.value}>
                {item.label}
              </option>
            ))}
          </select>
        </label>
        <label>
          多 Agent
          <select
            aria-label="多 Agent"
            className="editor-input mt-1"
            value={String(policy.multi_agent)}
            onChange={(e) => updateField({ multi_agent: e.target.value === 'true' })}
          >
            {ORCHESTRATION_MULTI_AGENT_OPTIONS.map((item) => (
              <option key={item.value} value={item.value}>
                {item.label}
              </option>
            ))}
          </select>
        </label>
        <label>
          审查要求
          <select
            aria-label="审查要求"
            className="editor-input mt-1"
            value={policy.review_requirement}
            onChange={(e) =>
              updateField({
                review_requirement: e.target.value as OrchestrationPolicyWire['review_requirement'],
              })
            }
          >
            {ORCHESTRATION_REVIEW_OPTIONS.map((item) => (
              <option key={item.value} value={item.value}>
                {item.label}
              </option>
            ))}
          </select>
        </label>
        <label className="u2-grid-full">
          自动运行偏好
          <select
            aria-label="自动运行偏好"
            className="editor-input mt-1"
            value={policy.auto_run_mode}
            onChange={(e) =>
              updateField({
                auto_run_mode: e.target.value as OrchestrationPolicyWire['auto_run_mode'],
              })
            }
          >
            {ORCHESTRATION_AUTO_RUN_OPTIONS.map((item) => (
              <option key={item.value} value={item.value}>
                {item.label}
              </option>
            ))}
          </select>
        </label>
        <label className="u2-grid-full">
          重规划策略
          <select
            aria-label="重规划策略"
            className="editor-input mt-1"
            value={policy.auto_replan_mode}
            onChange={(e) =>
              updateField({
                auto_replan_mode: e.target.value as OrchestrationPolicyWire['auto_replan_mode'],
              })
            }
          >
            {ORCHESTRATION_REPLAN_OPTIONS.map((item) => (
              <option key={item.value} value={item.value}>
                {item.label}
              </option>
            ))}
          </select>
        </label>
      </div>

      <p className="orchestration-safety-note">
        自动应用仍需完整暂停，且不能扩大权限或放宽显式约束。
      </p>

      <details className="agent-tech-details mt-2">
        <summary>策略技术标识</summary>
        <div className="agent-tech-row">
          <span className="font-mono">
            policy_id: {policy.policy_id} · scope: {scope} · task_matcher: {matcher} · v
            {data?.[scope].revision ?? 0}
          </span>
          <CopyButton text={policy.policy_id} label="复制策略 ID" />
        </div>
      </details>

      <div className="orchestration-actions">
        <button
          type="button"
          className="editor-button border-accent text-accent"
          disabled={busy || !data}
          onClick={() => void save()}
        >
          {busy ? '保存中…' : `保存策略（${ORCHESTRATION_SCOPE_LABELS[scope]}）`}
        </button>
        {isDirty && (
          <button
            type="button"
            className="editor-button"
            disabled={busy}
            onClick={discardCurrent}
          >
            放弃未保存修改
          </button>
        )}
        <button
          type="button"
          className="editor-button"
          disabled={busy}
          onClick={() => void refresh()}
        >
          重新加载策略
        </button>
      </div>
      {message && (
        <p role="status" className="mt-2">
          {message}
        </p>
      )}
    </details>
  )
}
