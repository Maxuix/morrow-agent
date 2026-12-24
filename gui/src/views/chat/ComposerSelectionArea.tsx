import { useEffect, useRef, type ReactNode, type RefObject } from 'react'
import type { ChatSettings, ChatSettingsView, ProviderSettingsView } from '../../api/settings'
import type { ModelRefWire } from '../../api/types'
import { isCredentialConfigured } from '../../api/types'
import {
  describePermissionPreset,
  formatModelIdentity,
  FULL_ACCESS_RISK_DETAIL,
  FULL_ACCESS_RISK_NOTE,
  HOST_LOCAL_RISK_DETAIL,
  HOST_LOCAL_RISK_NOTE,
  isHostLocalPermission,
  permissionShortLabel,
  permissionWideningImpact,
  type ActiveTaskBindingInfo,
} from '../lib/composerSelection'
import type { SelectionLayout } from '../lib/composerSelection'

import type { ComposerSelectionController } from './useComposerSelection'

export function ComposerSelectionShell({
  selection,
  slotRef,
  regionId,
  title,
  subtitle,
  align,
  layout,
  isSheet,
  role = 'region',
  onClose,
  children,
}: {
  selection?: ComposerSelectionController
  slotRef?: RefObject<HTMLDivElement | null>
  regionId?: string
  title: string
  subtitle?: string
  align: 'left' | 'right' | 'full'
  layout?: SelectionLayout
  isSheet?: boolean
  role?: 'region' | 'dialog' | 'menu'
  onClose?: () => void
  children: ReactNode
}) {
  const sheet = isSheet ?? selection?.isSheet ?? false
  const resolvedLayout = layout ?? selection!.layout
  const close = onClose ?? (() => selection!.close({ restoreFocus: sheet ? 'textarea' : 'trigger' }))
  const bodyRef = useRef<HTMLDivElement | null>(null)
  useEffect(() => {
    const body = bodyRef.current
    if (!body) return
    const active = body.querySelector<HTMLElement>('[aria-pressed="true"], .is-active')
    if (active && typeof active.scrollIntoView === 'function') {
      active.scrollIntoView({ block: 'nearest' })
    }
  }, [title])

  return (
    <div
      ref={slotRef ?? selection?.slotRef}
      className={sheet ? 'chat-selection-sheet' : 'chat-selection-slot'}
      data-sheet={sheet ? 'true' : 'false'}
    >
      <div className={sheet ? 'chat-reading selection-sheet-inner' : 'chat-reading'}>
        <section
          id={regionId ?? selection?.regionId}
          role={role}
          aria-label={title}
          className="selection-panel"
          data-align={sheet ? 'full' : align}
          style={sheet ? undefined : { maxHeight: `${resolvedLayout.maxPanelHeight}px` }}
        >
          <div className="selection-panel-head">
            <div className="selection-panel-titles">
              <h3>{title}</h3>
              {subtitle && <span className="selection-panel-subtitle">{subtitle}</span>}
            </div>
            <button
              type="button"
              className="selection-close editor-button"
              onClick={close}
            >
              {sheet ? '返回草稿' : '收起'}
            </button>
          </div>
          <div ref={bodyRef} className="selection-panel-body">
            {children}
          </div>
        </section>
      </div>
    </div>
  )
}

export function PermissionOptionGroup({
  presets,
  selected,
  effectivePermission,
  loading,
  loadError,
  onRetryLoad,
  busy,
  saveError,
  ariaLabel,
  inheritOption,
  onSelect,
}: {
  presets: ChatSettingsView['permission_presets']
  selected: ChatSettings['permission'] | null
  effectivePermission?: ChatSettings['permission'] | null
  loading: boolean
  loadError?: string
  onRetryLoad?: () => void
  busy: boolean
  saveError?: string
  ariaLabel: string
  inheritOption?: { shortLabel: string; description?: string }
  onSelect: (preset: ChatSettings['permission']) => void
}) {
  const effective = effectivePermission !== undefined ? effectivePermission : selected
  const showHostLocalRisk = isHostLocalPermission(effective)
  const showFullAccessRisk = effective === 'full-access-manual'
  const effectiveLabel = effective ? permissionShortLabel(effective, presets) : null

  if (loading && presets.length === 0) {
    return (
      <div className="selection-group" role="status">
        <p className="selection-status-note">正在读取权限…</p>
      </div>
    )
  }

  if (loadError && presets.length === 0) {
    return (
      <div className="selection-group" role="alert">
        <p className="selection-error">{loadError}</p>
        {onRetryLoad && (
          <button type="button" className="editor-button" onClick={onRetryLoad}>
            重试
          </button>
        )}
      </div>
    )
  }

  return (
    <div className="selection-group" role="group" aria-label={ariaLabel}>
      {loading && <p className="selection-status-note" role="status">正在读取权限</p>}
      <p className="menu-note">切换选项仅预设后续运行范围，不会立即执行命令或扩大既有授权。</p>
      {inheritOption && (
        <button
          type="button"
          className={`selection-option${selected === null ? ' is-selected' : ''}`}
          disabled={busy}
          aria-pressed={selected === null}
          onClick={() => onSelect(null)}
        >
          <span className="selection-option-head">
            <span className="selection-option-title">{inheritOption.shortLabel}</span>
            {selected === null && (
              <span className="selection-option-current" aria-label="当前选中">
                ✓ 当前
              </span>
            )}
          </span>
          {inheritOption.description && (
            <span className="selection-option-desc">{inheritOption.description}</span>
          )}
        </button>
      )}
      {presets.map(preset => {
        const meta = describePermissionPreset(preset)
        const isSelected = selected === preset.preset
        const wideningNote = permissionWideningImpact(effective, preset.preset)
        return (
          <button
            key={preset.preset}
            type="button"
            className={`selection-option${isSelected ? ' is-selected' : ''}`}
            disabled={busy || !preset.available}
            aria-pressed={isSelected}
            onClick={() => onSelect(preset.preset)}
          >
            <span className="selection-option-head">
              <span className="selection-option-title">{meta.shortLabel}</span>
              <span className="selection-option-current" aria-label={isSelected ? '当前选中' : undefined}>
                {isSelected ? '✓ 当前' : meta.summaryRisk || undefined}
              </span>
            </span>
            {meta.whereRun && meta.whereWrite && meta.whenAsk ? (
              <span className="selection-option-desc">
                在哪里运行：{meta.whereRun} · 可以写哪里：{meta.whereWrite} · 何时会再问：{meta.whenAsk}
              </span>
            ) : (
              meta.description && <span className="selection-option-desc">{meta.description}</span>
            )}
            {meta.techId && (
              <span className="menu-note font-mono">
                {meta.techId}
                {isSelected && meta.summaryRisk ? ` · ${meta.summaryRisk}` : ''}
              </span>
            )}
            {wideningNote && (
              <span className="selection-option-reason">{wideningNote}</span>
            )}
            {!preset.available && (
              <span className="selection-option-reason">{preset.reason || '当前不可用'}</span>
            )}
          </button>
        )
      })}
      {showHostLocalRisk && (
        <p className="selection-risk-note">
          <strong>{HOST_LOCAL_RISK_NOTE}</strong>
          <span> {HOST_LOCAL_RISK_DETAIL}</span>
        </p>
      )}
      {showFullAccessRisk && (
        <p className="selection-risk-note">
          <strong>{FULL_ACCESS_RISK_NOTE}</strong>
          <span> {FULL_ACCESS_RISK_DETAIL}</span>
        </p>
      )}
      {saveError && (
        <div role="alert" className="selection-error-box">
          <p className="selection-error">{saveError}</p>
          {effectiveLabel && (
            <p className="selection-status-note">当前生效权限仍为：{effectiveLabel}</p>
          )}
        </div>
      )}
    </div>
  )
}

export function ModelSelectionPanel({
  catalog,
  model,
  efforts,
  effort,
  busy,
  loading,
  loadError,
  onRetryLoad,
  saveError,
  listAriaLabel,
  sourceLabel,
  canInherit,
  activeBinding,
  presets,
  effortLabel,
  inheritEffortOption,
  onSelectModel,
  onSelectEffort,
  onInherit,
  onOpenSettings,
}: {
  catalog: ProviderSettingsView | null
  model: ModelRefWire | null
  efforts: string[]
  effort: string
  busy: boolean
  loading: boolean
  loadError?: string
  onRetryLoad?: () => void
  saveError?: string
  listAriaLabel: string
  sourceLabel: string
  canInherit: boolean
  activeBinding?: ActiveTaskBindingInfo
  presets?: ChatSettingsView['permission_presets']
  effortLabel: (effort: string) => string
  inheritEffortOption?: {
    label: string
    selected: boolean
    disabled?: boolean
    onSelect: () => void
  }
  onSelectModel: (model: ModelRefWire) => void
  onSelectEffort: (effort: string | null) => void
  onInherit?: () => void
  onOpenSettings?: () => void
}) {
  const providers = catalog?.providers ?? []
  const selectedProvider = providers.find(p => p.provider_id === model?.provider_id)
  const selectedExists = !!selectedProvider?.models.some(m => m.model_id === model?.model_id)
  const selectedCredentialMissing = Boolean(selectedProvider && selectedExists && !isCredentialConfigured(selectedProvider.credential_status))
  const showEffort = efforts.length > 0 || (!!effort && !efforts.includes(effort))

  return (
    <div className="selection-model-stack">
      {activeBinding?.isRunningOrInterrupted && (
        <div className="selection-binding-card" role="note" aria-label="运行与新消息设置区分">
          <div className="selection-binding-row">
            <span className="selection-binding-label">
              {activeBinding.isInterrupted ? '中断任务将沿用' : '本次任务使用'}
            </span>
            <span className="selection-binding-value">
              {activeBinding.known && activeBinding.model
                ? `${formatModelIdentity(activeBinding.model)}${activeBinding.effort ? ` · ${effortLabel(activeBinding.effort)}` : ''}${activeBinding.permissionPreset ? ` · ${permissionShortLabel(activeBinding.permissionPreset, presets)}` : ''}`
                : activeBinding.fallbackText}
            </span>
          </div>
          <div className="selection-binding-row">
            <span className="selection-binding-label">新消息将使用</span>
            <span className="selection-binding-value">
              {model ? `${formatModelIdentity(model)}${effort ? ` · ${effortLabel(effort)}` : ''}` : '未选择模型'}
            </span>
          </div>
          <p className="selection-status-note">
            新选择仅用于后续新消息；恢复或继续原任务沿用原任务设置，不会改写已提交请求。
          </p>
        </div>
      )}

      {loading && !catalog && (
        <p className="selection-status-note" role="status">正在读取模型…</p>
      )}
      {loadError && !catalog && (
        <div className="selection-error-box" role="alert">
          <p className="selection-error">{loadError}</p>
          {onRetryLoad && (
            <button type="button" className="editor-button" onClick={onRetryLoad}>
              重试
            </button>
          )}
        </div>
      )}

      <div className="selection-group" role="region" aria-label={listAriaLabel}>
        {model && catalog && !selectedExists && (
          <button
            type="button"
            className="selection-option is-selected"
            disabled
            aria-pressed="true"
          >
            <span className="selection-option-head">
              <span className="selection-option-title">
                已不可用：{formatModelIdentity(model)}
              </span>
              <span className="selection-option-current">✓ 当前</span>
            </span>
            <span className="selection-option-reason">当前模型已不在可用配置中，请重新选择或调整设置。</span>
          </button>
        )}

        {model && catalog && selectedCredentialMissing && (
          <p className="selection-risk-note" role="status">
            当前默认模型「{formatModelIdentity(model)}」所属服务尚未配置凭据，目前无法连通或发送。
          </p>
        )}

        {catalog && providers.length === 0 && (
          <p className="selection-status-note">尚未连接任何模型服务，请先前往模型设置连接 Provider。</p>
        )}

        {providers.map(provider => (
          <div key={provider.provider_id} className="selection-provider-group" role="group" aria-label={provider.provider_id}>
            <div className="selection-provider-heading">
              <span>{provider.provider_id}</span>
              {!isCredentialConfigured(provider.credential_status) && (
                <span className="selection-provider-warn">缺少凭据</span>
              )}
            </div>
            {provider.models.length === 0 ? (
              <p className="selection-status-note">此服务尚未配置模型</p>
            ) : (
              provider.models.map(item => {
                const isSelected =
                  model?.provider_id === provider.provider_id && model?.model_id === item.model_id
                return (
                  <button
                    key={`${provider.provider_id}/${item.model_id}`}
                    type="button"
                    className={`selection-option${isSelected ? ' is-selected' : ''}`}
                    disabled={busy || !isCredentialConfigured(provider.credential_status)}
                    aria-pressed={isSelected}
                    onClick={() => onSelectModel({ provider_id: provider.provider_id, model_id: item.model_id })}
                  >
                    <span className="selection-option-head">
                      <span className="selection-option-title">{item.model_id}</span>
                      {isSelected && (
                        <span className="selection-option-current" aria-label="当前选中">
                          ✓ 当前
                        </span>
                      )}
                    </span>
                    {!isCredentialConfigured(provider.credential_status) && (
                      <span className="selection-option-reason">缺少凭据，请在 Provider 设置中配置后使用</span>
                    )}
                  </button>
                )
              })
            )}
          </div>
        ))}
      </div>

      {showEffort && (
        <div className="selection-effort-group" role="region" aria-label="思考程度">
          <div className="selection-section-label">思考程度</div>
          <div className="selection-effort-row">
            {inheritEffortOption && (
              <button
                type="button"
                className={`selection-effort-chip editor-button${inheritEffortOption.selected ? ' is-selected' : ''}`}
                disabled={busy || inheritEffortOption.disabled}
                aria-pressed={inheritEffortOption.selected}
                onClick={inheritEffortOption.onSelect}
              >
                {inheritEffortOption.label}{inheritEffortOption.selected ? ' ✓' : ''}
              </button>
            )}
            <button
              type="button"
              className={`selection-effort-chip editor-button${!inheritEffortOption?.selected && effort === '' ? ' is-selected' : ''}`}
              disabled={busy}
              aria-pressed={!inheritEffortOption?.selected && effort === ''}
              onClick={() => onSelectEffort(null)}
            >
              接口默认{!inheritEffortOption?.selected && effort === '' ? ' ✓' : ''}
            </button>
            {effort && !efforts.includes(effort) && (
              <button
                type="button"
                className="selection-effort-chip editor-button is-selected"
                disabled
                aria-pressed="true"
              >
                已不可用：{effort} ✓
              </button>
            )}
            {efforts.map(item => {
              const active = effort === item
              return (
                <button
                  key={item}
                  type="button"
                  className={`selection-effort-chip editor-button${active ? ' is-selected' : ''}`}
                  disabled={busy}
                  aria-pressed={active}
                  onClick={() => onSelectEffort(item)}
                >
                  {effortLabel(item)}{active ? ' ✓' : ''}
                </button>
              )
            })}
          </div>
        </div>
      )}

      <div className="selection-panel-footer">
        <p className="selection-source-note">来源：{sourceLabel}</p>
        <div className="selection-footer-actions">
          {onInherit && canInherit && (
            <button
              type="button"
              className="editor-button"
              disabled={busy}
              onClick={onInherit}
            >
              恢复继承
            </button>
          )}
          {onOpenSettings && (
            <button type="button" className="editor-button" onClick={onOpenSettings}>
              打开 Provider 设置
            </button>
          )}
        </div>
      </div>

      {saveError && (
        <div role="alert" className="selection-error-box">
          <p className="selection-error">{saveError}</p>
          {model && (
            <p className="selection-status-note">当前生效模型仍为：{formatModelIdentity(model)}</p>
          )}
        </div>
      )}
    </div>
  )
}
