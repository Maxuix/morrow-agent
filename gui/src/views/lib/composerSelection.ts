import type { ExecutionView, RecoveryStatus } from '../../api/chat'
import type { ChatPermissionsView, ChatSettings, ChatSettingsView, ProviderSettingsView } from '../../api/settings'
import type { ModelRefWire, TaskPlanViewWire } from '../../api/types'
import { executionBusy } from './execution'

export type SelectionPanelKind = 'permission' | 'model' | 'plus' | 'command' | 'workflow'

export type PermissionPresetId = NonNullable<ChatSettings['permission']>

export interface PermissionPresetMeta {
  shortLabel: string
  summaryRisk: string
  description: string
  isHostLocal: boolean
  techId?: string
  whereRun?: string
  whereWrite?: string
  whenAsk?: string
}

export const HOST_LOCAL_RISK_NOTE = '本机命令可访问项目外资源。'
export const HOST_LOCAL_RISK_DETAIL = '两种本机模式均无系统隔离，命令可能访问项目外文件和网络。'
export const FULL_ACCESS_RISK_NOTE = '完整访问无系统隔离，可触及项目外用户文件、网络与凭据。'
export const FULL_ACCESS_RISK_DETAIL = '扩大到完整访问不会自动扩大已有授权；仍需手动开启本次运行授权，且每条主机命令逐条批准。'

const PRESET_META: Record<PermissionPresetId, PermissionPresetMeta> = {
  manual: {
    shortLabel: '本机执行',
    summaryRisk: '无系统隔离',
    description: '可直接改项目文件、运行本机命令。部分操作需你批准。',
    isHostLocal: true,
    techId: 'manual',
    whereRun: '在本机直接运行（无系统隔离）',
    whereWrite: '项目文件及本机可访问路径',
    whenAsk: '写入与高风险命令按手动审批规则询问',
  },
  'auto-safe': {
    shortLabel: '本机执行 · 自动批准安全项',
    summaryRisk: '无系统隔离',
    description: '',
    isHostLocal: true,
    techId: 'auto-safe',
    whereRun: '在本机直接运行（无系统隔离）',
    whereWrite: '项目文件及本机可访问路径',
    whenAsk: '低风险安全操作自动批准，其余按服务策略询问',
  },
  'auto-sandboxed': {
    shortLabel: '沙箱执行',
    summaryRisk: '临时副本 · 默认断网',
    description: '命令在临时副本中运行，默认断网。把沙箱改动写回项目须批准。',
    isHostLocal: false,
    techId: 'auto-sandboxed',
    whereRun: '在隔离沙箱中运行（默认断网）',
    whereWrite: '仅沙箱临时副本',
    whenAsk: '把沙箱改动写回项目或越界访问时询问',
  },
  'full-access-manual': {
    shortLabel: '完整访问',
    summaryRisk: '无系统隔离 · 需本次授权 · 逐条批准',
    description: '使用完整主机能力须为本次运行授权。此类主机命令仍须逐条批准。',
    isHostLocal: false,
    techId: 'full-access-manual',
    whereRun: '在本机完整主机运行（无系统隔离）',
    whereWrite: '用户文件、网络与凭据等主机资源',
    whenAsk: '须开启本次运行授权，且每条主机命令逐条批准',
  },
}

export function isHostLocalPermission(preset: string | null | undefined): boolean {
  return preset === 'manual' || preset === 'auto-safe'
}

export function permissionWideningImpact(
  current: ChatSettings['permission'] | null | undefined,
  candidate: NonNullable<ChatSettings['permission']>,
): string | null {
  if (!current || current === candidate) return null
  if (candidate === 'full-access-manual') {
    return '扩大权限影响：切换后可申请本次完整主机授权，涉及项目外文件、网络和凭据；已有授权不会自动扩大。'
  }
  if (current === 'auto-sandboxed' && (candidate === 'manual' || candidate === 'auto-safe')) {
    return '扩大权限影响：从沙箱切换为本机执行后将失去系统隔离，命令可访问项目外资源。'
  }
  return null
}

export function describePermissionPreset(preset: {
  preset: string
  label: string
  available?: boolean
  reason?: string | null
}): PermissionPresetMeta {
  if (preset.preset === 'auto-safe') {
    return {
      ...PRESET_META['auto-safe'],
      description: preset.label || '可直接改项目文件、运行本机命令。安全操作自动批准，其余按服务策略审批。',
    }
  }
  const known = PRESET_META[preset.preset as PermissionPresetId]
  if (known) return known
  return {
    shortLabel: preset.label || preset.preset,
    summaryRisk: '',
    description: preset.label && preset.label !== preset.preset ? preset.label : '',
    isHostLocal: false,
    techId: preset.preset,
  }
}

export function permissionShortLabel(
  presetId: string | null | undefined,
  presets: ChatSettingsView['permission_presets'] = [],
): string {
  if (!presetId) return '权限'
  const match = presets.find(p => p.preset === presetId)
  if (match) return describePermissionPreset(match).shortLabel
  const known = PRESET_META[presetId as PermissionPresetId]
  return known ? known.shortLabel : presetId
}

export function formatPermissionTrigger(
  presetId: ChatSettings['permission'] | null | undefined,
  presets: ChatSettingsView['permission_presets'] = [],
  options?: { scopePrefix?: string; hostAllowed?: boolean },
): {
  label: string
  riskSummary: string
  ariaLabel: string
  title: string
} {
  const prefix = options?.scopePrefix ?? '权限'
  if (!presetId) {
    return {
      label: '权限',
      riskSummary: '',
      ariaLabel: `${prefix}：尚未读取`,
      title: `${prefix}预设与授权`,
    }
  }
  const match = presets.find(p => p.preset === presetId)
  const meta = match
    ? describePermissionPreset(match)
    : PRESET_META[presetId as PermissionPresetId] ?? {
        shortLabel: presetId,
        summaryRisk: '',
        description: '',
        isHostLocal: false,
      }
  const riskSummary =
    presetId === 'full-access-manual' && options?.hostAllowed
      ? '已允许本次 Host'
      : meta.summaryRisk
  const summaryText = riskSummary ? `${meta.shortLabel} · ${riskSummary}` : meta.shortLabel
  const detailText = meta.isHostLocal ? `${summaryText}，${HOST_LOCAL_RISK_NOTE}` : summaryText
  return {
    label: meta.shortLabel,
    riskSummary,
    ariaLabel: `${prefix}：${detailText}`,
    title: meta.description ? `${meta.shortLabel}：${meta.description}` : meta.shortLabel,
  }
}

function middleTruncate(text: string, maxLen: number, headHint = 5): string {
  if (text.length <= maxLen) return text
  if (maxLen <= 4) return text.slice(0, maxLen)
  const head = Math.max(2, Math.min(headHint, maxLen - 3))
  const tail = Math.max(2, maxLen - head - 1)
  return `${text.slice(0, head)}…${text.slice(-tail)}`
}

function commonPrefixLength(a: string, b: string): number {
  const limit = Math.min(a.length, b.length)
  let i = 0
  while (i < limit && a[i] === b[i]) i += 1
  return i
}

function commonSuffixLength(a: string, b: string): number {
  const limit = Math.min(a.length, b.length)
  let i = 0
  while (i < limit && a[a.length - 1 - i] === b[b.length - 1 - i]) i += 1
  return i
}

/**
 * Compact toolbar label for a model:
 * - preserves distinguishing suffix (e.g. `atlas…standard`, `atlas…extended`)
 * - includes provider short name whenever multiple providers share the same model_id
 */
export function formatModelCompactLabel(
  model: ModelRefWire | null,
  catalog: ProviderSettingsView | null,
  maxModelLen = 18,
): string {
  if (!model) return '选择模型'
  const providers = catalog?.providers ?? []
  const matchingProviders = providers.filter(p => p.models.some(m => m.model_id === model.model_id))
  const selectedProvider = providers.find(p => p.provider_id === model.provider_id)
  const hasModel = !!selectedProvider?.models.some(m => m.model_id === model.model_id)
  const needsProvider = matchingProviders.length > 1 || (providers.length > 0 && !hasModel)

  const otherModelIds = [...new Set(
    providers.flatMap(p => p.models.map(m => m.model_id)).filter(id => id !== model.model_id),
  )]

  const modelBudget = needsProvider ? Math.max(12, maxModelLen - 4) : maxModelLen
  const compactId = compactDistinguishableId(model.model_id, otherModelIds, modelBudget)
  if (!needsProvider) return compactId
  const compactProvider = middleTruncate(model.provider_id, 10, 5)
  return `${compactProvider} / ${compactId}`
}

function compactDistinguishableId(modelId: string, others: string[], maxLen: number): string {
  if (modelId.length <= maxLen) return modelId
  if (others.length === 0) return middleTruncate(modelId, maxLen, 6)

  // Find the closest sibling by longest common prefix + suffix so we keep the differing part visible.
  let bestPrefix = 0
  let bestSuffix = 0
  let bestScore = -1
  for (const other of others) {
    const p = commonPrefixLength(modelId, other)
    const s = commonSuffixLength(modelId, other)
    const score = p + s
    if (score > bestScore) {
      bestScore = score
      bestPrefix = p
      bestSuffix = s
    }
  }

  // Common case: shared prefix (e.g. `atlas-reasoning-`) with differing suffix (`standard` vs `extended`).
  if (bestPrefix >= 4 && bestSuffix < modelId.length - bestPrefix) {
    const diffLen = modelId.length - bestPrefix
    const maxTail = Math.max(6, maxLen - 5)
    if (diffLen <= maxTail) {
      const headLen = Math.max(3, maxLen - diffLen - 1)
      return `${modelId.slice(0, headLen)}…${modelId.slice(-diffLen)}`
    }
    const tailLen = Math.max(6, maxLen - 5)
    const headLen = Math.max(3, maxLen - tailLen - 1)
    return `${modelId.slice(0, headLen)}…${modelId.slice(-tailLen)}`
  }

  // Differing prefix with shared suffix.
  if (bestSuffix >= 4 && bestPrefix < modelId.length - bestSuffix) {
    const diffLen = modelId.length - bestSuffix
    const headLen = Math.min(diffLen, maxLen - 4)
    const tailLen = Math.max(2, maxLen - headLen - 1)
    return `${modelId.slice(0, headLen)}…${modelId.slice(-tailLen)}`
  }

  return middleTruncate(modelId, maxLen, 6)
}

export function formatModelIdentity(model: ModelRefWire): string {
  return `${model.provider_id} / ${model.model_id}`
}

export function modelSourceDisplay(scope: string | undefined, isDraft = false, isPlanDraft = false): string {
  if (isPlanDraft) return '生成计划将写入新会话设置'
  if (isDraft) return '本条消息单独指定'
  return (
    {
      session: '当前会话单独指定',
      workspace: '本项目指定',
      global: '沿用全局默认',
      adapter: '接口默认',
    }[scope ?? ''] ?? (scope || '默认设置')
  )
}

export interface ActiveTaskBindingInfo {
  isRunningOrInterrupted: boolean
  isInterrupted: boolean
  known: boolean
  model: ModelRefWire | null
  effort: string
  permissionPreset: string | null
  fallbackText: string
}

export function resolveActiveTaskBinding({
  execution,
  permissions,
  planView,
  recoveryStatus,
  queuePaused,
}: {
  execution: ExecutionView | null | undefined
  permissions: ChatPermissionsView | null | undefined
  planView?: TaskPlanViewWire | null
  recoveryStatus?: RecoveryStatus | null
  queuePaused?: boolean
}): ActiveTaskBindingInfo {
  const recoveryActive = recoveryStatus != null && recoveryStatus.display_state !== 'idle'
  const isRunningOrInterrupted = executionBusy(execution) || recoveryActive || !!queuePaused
  const isInterrupted =
    execution?.state === 'paused' ||
    execution?.state === 'needs_recovery' ||
    !!queuePaused ||
    (recoveryStatus != null &&
      ['paused', 'resumable', 'needs_review', 'unknown_side_effect', 'quarantined', 'unsupported'].includes(
        recoveryStatus.display_state,
      ))

  if (!isRunningOrInterrupted) {
    return {
      isRunningOrInterrupted: false,
      isInterrupted: false,
      known: false,
      model: null,
      effort: '',
      permissionPreset: null,
      fallbackText: '',
    }
  }

  // Only trust permissions.snapshot when it verifiably matches the active agent_run_id.
  // Never infer a historical or interrupted task's model from current composer settings.
  if (
    execution?.agent_run_id &&
    permissions?.snapshot &&
    permissions.snapshot.agent_run_id === execution.agent_run_id
  ) {
    return {
      isRunningOrInterrupted: true,
      isInterrupted,
      known: true,
      model: permissions.snapshot.model,
      effort: permissions.snapshot.generation?.reasoning_effort ?? '',
      permissionPreset: permissions.snapshot.permission_preset,
      fallbackText: '',
    }
  }

  if (execution?.owner === 'planning' && planView?.binding?.context_ref?.model) {
    const gen = planView.binding.context_ref.generation as { reasoning_effort?: unknown } | null | undefined
    return {
      isRunningOrInterrupted: true,
      isInterrupted,
      known: true,
      model: planView.binding.context_ref.model,
      effort: typeof gen?.reasoning_effort === 'string' ? gen.reasoning_effort : '',
      permissionPreset: null,
      fallbackText: '',
    }
  }

  return {
    isRunningOrInterrupted: true,
    isInterrupted,
    known: false,
    model: null,
    effort: '',
    permissionPreset: null,
    fallbackText: '继续使用原任务设置',
  }
}

export interface SelectionLayout {
  mode: 'inline' | 'sheet'
  maxPanelHeight: number
}

export function computeSelectionLayout({
  containerHeight,
  headerHeight,
  bottomHeight,
}: {
  containerHeight: number
  headerHeight: number
  bottomHeight: number
}): SelectionLayout {
  if (!(containerHeight > 0)) {
    return { mode: 'inline', maxPanelHeight: 360 }
  }
  const minTranscript = Math.min(72, Math.max(0, Math.floor(containerHeight * 0.14)))
  const available = containerHeight - headerHeight - bottomHeight - minTranscript
  if (available < 148) {
    return {
      mode: 'sheet',
      maxPanelHeight: Math.max(120, containerHeight - headerHeight),
    }
  }
  return {
    mode: 'inline',
    maxPanelHeight: Math.min(360, available),
  }
}
