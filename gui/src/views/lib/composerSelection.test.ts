import { describe, expect, it } from 'vitest'
import type { ExecutionView, RecoveryStatus } from '../../api/chat'
import type { ChatPermissionsView, ProviderSettingsView } from '../../api/settings'
import {
  computeSelectionLayout,
  describePermissionPreset,
  formatModelCompactLabel,
  formatPermissionTrigger,
  HOST_LOCAL_RISK_NOTE,
  isHostLocalPermission,
  modelSourceDisplay,
  resolveActiveTaskBinding,
} from './composerSelection'

const catalog: ProviderSettingsView = {
  revision: 1,
  active_model: { provider_id: 'lab', model_id: 'alpha' },
  adapters: [],
  presets: [],
  providers: [
    {
      provider_id: 'lab',
      adapter: 'openai',
      base_url: 'https://lab.example/v1',
      credential_status: 'unchecked',
      last_test: null,
      models: [
        { model_id: 'alpha', api_model_id: 'alpha', capabilities: null },
        { model_id: 'atlas-reasoning-2026-standard', api_model_id: 'atlas-std', capabilities: null },
        { model_id: 'atlas-reasoning-2026-extended', api_model_id: 'atlas-ext', capabilities: null },
      ],
    },
    {
      provider_id: 'local',
      adapter: 'openai',
      base_url: 'http://127.0.0.1:11434/v1',
      credential_status: 'unchecked',
      last_test: null,
      models: [{ model_id: 'alpha', api_model_id: 'alpha', capabilities: null }],
    },
  ],
}

describe('permission presentation', () => {
  it('maps the four presets without misleading isolation or approval promises', () => {
    const manual = describePermissionPreset({ preset: 'manual', label: 'server manual' })
    const autoSafe = describePermissionPreset({ preset: 'auto-safe', label: '项目写入与主机命令直接执行，自动批准安全操作' })
    const sandbox = describePermissionPreset({ preset: 'auto-sandboxed', label: 'server sandbox' })
    const full = describePermissionPreset({ preset: 'full-access-manual', label: 'server full' })
    const unknown = describePermissionPreset({ preset: 'future-mode', label: '未来模式说明' })

    expect(manual.shortLabel).toBe('本机执行')
    expect(autoSafe.shortLabel).toBe('本机执行 · 自动批准安全项')
    expect(autoSafe.techId).toBe('auto-safe')
    expect(manual.whereRun).toContain('本机')
    expect(autoSafe.whenAsk).toContain('自动批准')
    expect(sandbox.whereRun).toContain('沙箱')
    expect(full.whenAsk).toContain('逐条批准')
    expect(autoSafe.description).toBe('项目写入与主机命令直接执行，自动批准安全操作')
    expect(sandbox.shortLabel).toBe('沙箱执行')
    expect(full.shortLabel).toBe('完整访问')
    expect(unknown.shortLabel).toBe('未来模式说明')

    for (const meta of [manual, autoSafe, sandbox, full]) {
      const combined = `${meta.shortLabel} ${meta.description} ${meta.summaryRisk}`
      expect(combined).not.toContain('只限项目')
      expect(combined).not.toContain('每步询问')
      expect(combined).not.toContain('更安全')
    }
    expect(autoSafe.shortLabel).not.toContain('减少')
    expect(isHostLocalPermission('manual')).toBe(true)
    expect(isHostLocalPermission('auto-safe')).toBe(true)
    expect(isHostLocalPermission('auto-sandboxed')).toBe(false)
    expect(isHostLocalPermission('full-access-manual')).toBe(false)
  })

  it('keeps 本机 and short risk summary when collapsed', () => {
    const manual = formatPermissionTrigger('manual', [])
    expect(manual.label).toContain('本机')
    expect(manual.riskSummary).toBe('无系统隔离')
    expect(manual.ariaLabel).toContain(HOST_LOCAL_RISK_NOTE)

    const autoSafe = formatPermissionTrigger('auto-safe', [])
    expect(autoSafe.label).toContain('本机')
    expect(autoSafe.riskSummary).toBe('无系统隔离')

    const fullHost = formatPermissionTrigger('full-access-manual', [], { hostAllowed: true })
    expect(fullHost.label).toBe('完整访问')
    expect(fullHost.riskSummary).toContain('Host')
  })
})

describe('model compact labels and source display', () => {
  it('preserves distinguishing suffixes for long same-prefix models', () => {
    const std = formatModelCompactLabel({ provider_id: 'lab', model_id: 'atlas-reasoning-2026-standard' }, catalog)
    const ext = formatModelCompactLabel({ provider_id: 'lab', model_id: 'atlas-reasoning-2026-extended' }, catalog)
    expect(std).not.toBe(ext)
    expect(std).toContain('standard')
    expect(ext).toContain('extended')
  })

  it('includes provider short name when duplicate model IDs exist across providers', () => {
    const labAlpha = formatModelCompactLabel({ provider_id: 'lab', model_id: 'alpha' }, catalog)
    const localAlpha = formatModelCompactLabel({ provider_id: 'local', model_id: 'alpha' }, catalog)
    expect(labAlpha).toBe('lab / alpha')
    expect(localAlpha).toBe('local / alpha')
    expect(labAlpha).not.toBe(localAlpha)
  })

  it('annotates draft, plan draft, session, workspace, and global sources clearly', () => {
    expect(modelSourceDisplay('workspace', false, false)).toBe('本项目指定')
    expect(modelSourceDisplay('global', false, false)).toBe('沿用全局默认')
    expect(modelSourceDisplay('session', false, false)).toBe('当前会话单独指定')
    expect(modelSourceDisplay('workspace', true, false)).toBe('本条消息单独指定')
    expect(modelSourceDisplay('workspace', false, true)).toBe('生成计划将写入新会话设置')
  })
})

describe('active and interrupted task binding resolution', () => {
  const baseExecution: ExecutionView = {
    protocol_version: 1,
    owner: 'chat',
    state: 'running',
    phase: null,
    agent_run_id: 'run_live_1',
    workflow_run_id: null,
    root_session_id: null,
    leaf: false,
    node_run_ids: [],
    planning_operation_id: null,
    allowed_actions: ['stop'],
    accepts_chat_input: true,
    executions: [],
    revision: 1,
    updated_at: '2026-12-13T00:00:00Z',
  }

  const basePermissions: ChatPermissionsView = {
    run_ids: ['run_live_1'],
    next_run_cursor: null,
    snapshot: {
      agent_run_id: 'run_live_1',
      model: { provider_id: 'lab', model_id: 'alpha' },
      generation: { reasoning_effort: 'high' },
      sources: {},
      permission_preset: 'manual',
      permission: null,
    },
    grants: [],
    next_grant_cursor: null,
    session_scopes: { items: [], next_cursor: null },
  }

  it('uses snapshot binding only when agent_run_id matches the live execution', () => {
    const resolved = resolveActiveTaskBinding({ execution: baseExecution, permissions: basePermissions })
    expect(resolved.isRunningOrInterrupted).toBe(true)
    expect(resolved.known).toBe(true)
    expect(resolved.model).toEqual({ provider_id: 'lab', model_id: 'alpha' })
    expect(resolved.effort).toBe('high')
    expect(resolved.permissionPreset).toBe('manual')
  })

  it('never infers historical binding when agent_run_id is missing or paused', () => {
    const pausedExecution: ExecutionView = { ...baseExecution, state: 'paused', agent_run_id: null, allowed_actions: ['resume'] }
    const recoveryStatus = { display_state: 'paused' } as RecoveryStatus
    const resolved = resolveActiveTaskBinding({
      execution: pausedExecution,
      permissions: basePermissions,
      recoveryStatus,
      queuePaused: true,
    })
    expect(resolved.isRunningOrInterrupted).toBe(true)
    expect(resolved.isInterrupted).toBe(true)
    expect(resolved.known).toBe(false)
    expect(resolved.model).toBeNull()
    expect(resolved.fallbackText).toBe('继续使用原任务设置')
  })
})

describe('selection layout height budget', () => {
  it('stays inline up to 360px when height allows and switches to sheet on low height', () => {
    expect(computeSelectionLayout({ containerHeight: 0, headerHeight: 0, bottomHeight: 0 })).toEqual({
      mode: 'inline',
      maxPanelHeight: 360,
    })
    expect(computeSelectionLayout({ containerHeight: 720, headerHeight: 52, bottomHeight: 160 })).toEqual({
      mode: 'inline',
      maxPanelHeight: 360,
    })
    expect(computeSelectionLayout({ containerHeight: 360, headerHeight: 52, bottomHeight: 180 })).toEqual({
      mode: 'sheet',
      maxPanelHeight: 308,
    })
  })
})
