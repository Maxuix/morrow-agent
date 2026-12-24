import { useEffect, useId, useRef, useState } from 'react'
import type { ApiClient } from '../../api/client'
import type { ChatSettings, ProviderSettingsView } from '../../api/settings'
import { isCredentialConfigured } from '../../api/types'
import { ModelSelectionPanel, PermissionOptionGroup } from '../chat/ComposerSelectionArea'
import { ChatSettingsLoadError, effortLabel, useChatSettings } from '../ChatSettingsBar'
import {
  describePermissionPreset,
  formatModelIdentity,
  formatPermissionTrigger,
  HOST_LOCAL_RISK_NOTE,
  isHostLocalPermission,
  permissionShortLabel,
} from '../lib/composerSelection'

export interface WorkspaceModelStatus {
  loaded: boolean
  ready: boolean
  modelLabel: string | null
  reason: string
  error: string
}

export function WorkspaceModelDefaults({
  client,
  workspaceId,
  workspaceName,
  catalog,
  onStatusChange,
}: {
  client: ApiClient
  workspaceId: string
  workspaceName: string
  catalog: ProviderSettingsView | null
  onStatusChange?: (status: WorkspaceModelStatus) => void
}) {
  const settings = useChatSettings({
    client,
    workspace: workspaceId,
    session: null,
    active: false,
    onPermission: () => {},
  })
  const document = settings.value?.documents.workspace.settings
  const globalSettings = settings.value?.documents.global.settings
  const model = document?.model ?? null
  const globalModel = globalSettings?.model ?? catalog?.active_model ?? null
  const effectiveModel = model ?? globalModel

  const effortsFor = (ref: ChatSettings['model']) =>
    catalog?.providers
      .find(p => p.provider_id === ref?.provider_id)
      ?.models.find(m => m.model_id === ref?.model_id)
      ?.effective_capabilities?.reasoning_efforts ?? []

  const effort = document?.generation?.reasoning_effort
  const inheritedEffort = globalSettings?.generation?.reasoning_effort
  const effectiveEffort = document?.generation ? effort : inheritedEffort
  const availableEfforts = effortsFor(effectiveModel)
  const canInheritEffort = !inheritedEffort || availableEfforts.includes(inheritedEffort)
  const effectiveProvider = catalog?.providers.find(p => p.provider_id === effectiveModel?.provider_id)
  const effectiveModelEntry = effectiveProvider?.models.find(m => m.model_id === effectiveModel?.model_id)
  const configured = !!effectiveModel && !!effectiveModelEntry
  const unsupportedEffort = !!effectiveEffort && !availableEfforts.includes(effectiveEffort)
  const unavailablePermission = settings.permissionPresets.find(p => p.preset === settings.permission && !p.available)

  useEffect(() => {
    if (!onStatusChange) return
    const loaded = settings.value !== null
    const modelLabel = effectiveModel ? formatModelIdentity(effectiveModel) : null
    const reason = settings.error
      ? settings.error
      : !effectiveModel
        ? '尚未选择模型'
        : !effectiveProvider || !effectiveModelEntry
          ? '所选模型已不在目录中'
          : !isCredentialConfigured(effectiveProvider.credential_status)
            ? `服务 ${effectiveProvider.provider_id} 尚未配置凭据`
            : unsupportedEffort
              ? '当前模型不支持已选思考参数'
              : unavailablePermission
                ? unavailablePermission.reason || '当前权限不可用'
                : settings.ready ? '已就绪' : '请检查模型与权限设置'
    onStatusChange({
      loaded,
      ready: loaded && !settings.error && settings.ready && isCredentialConfigured(effectiveProvider?.credential_status) && configured && !unsupportedEffort,
      modelLabel,
      reason,
      error: settings.error,
    })
  }, [
    onStatusChange,
    settings.value,
    settings.error,
    effectiveModel,
    effectiveProvider,
    effectiveModelEntry,
    configured, settings.ready, unsupportedEffort, unavailablePermission,
  ])

  const globalPermission = globalSettings?.permission ?? 'manual'
  const effectiveProjectPermission = document?.permission ?? globalPermission
  const permTrigger = formatPermissionTrigger(effectiveProjectPermission, settings.permissionPresets, {
    scopePrefix: '项目默认权限',
  })
  const matchedPermPreset = settings.permissionPresets.find(p => p.preset === effectiveProjectPermission)
  const permMeta = matchedPermPreset ? describePermissionPreset(matchedPermPreset) : null

  const [modelOpen, setModelOpen] = useState(false)
  const [permOpen, setPermOpen] = useState(false)
  const [replacement, setReplacement] = useState<{ model: ChatSettings['model'] } | null>(null)
  const modelBtnRef = useRef<HTMLButtonElement | null>(null)
  const permBtnRef = useRef<HTMLButtonElement | null>(null)
  const modelPanelId = useId()
  const permPanelId = useId()

  const isModelOpen = modelOpen || replacement !== null
  const isPermOpen = permOpen
  const hasWorkspaceOverride = Boolean(document?.model || document?.permission || document?.generation)
  const canAdjustEfforts = availableEfforts.length > 0 || (!!effectiveEffort && !availableEfforts.includes(effectiveEffort))

  const modelSourceNote = document?.model
    ? `来源：本项目指定（${workspaceName}，不会改动全局默认）`
    : globalModel
      ? '来源：沿用全局默认'
      : '来源：全局未配置，本项目也未单独指定'

  const modelBroken = Boolean(effectiveModel && catalog && !configured)
  const modelMissingCred = Boolean(effectiveModel && catalog && configured && !isCredentialConfigured(effectiveProvider?.credential_status))
  const effortSuffix =
    !modelBroken && !modelMissingCred && effectiveEffort && availableEfforts.includes(effectiveEffort)
      ? ` · 思考：${effortLabel(effectiveEffort)}`
      : !modelBroken && !modelMissingCred && document?.generation && availableEfforts.length > 0
        ? ' · 思考：接口默认'
        : ''
  const modelSummaryText = effectiveModel
    ? modelBroken
      ? `原模型不可用（${formatModelIdentity(effectiveModel)}）`
      : modelMissingCred
        ? `${formatModelIdentity(effectiveModel)}（待配置凭据）`
        : `${formatModelIdentity(effectiveModel)}${effortSuffix}`
    : catalog && catalog.providers.length === 0
      ? '尚未连接服务'
      : '尚未指定模型'

  const permSummaryText = `${document?.permission ? '' : '沿用全局 · '}${permTrigger.label}${
    permTrigger.riskSummary ? ` · ${permTrigger.riskSummary}` : ''
  }`

  const permDetailText = isHostLocalPermission(effectiveProjectPermission)
    ? HOST_LOCAL_RISK_NOTE
    : permMeta?.description || ''

  return (
    <section className="settings-summary-card workspace-model-defaults" aria-label="当前项目默认设置">
      <div className="settings-summary-head">
        <div>
          <h3>项目默认 · {workspaceName}</h3>
          <p className="settings-summary-scope">
            作用域：仅作用于项目「{workspaceName}」
          </p>
        </div>
      </div>

      <ChatSettingsLoadError settings={settings} />

      <div className="settings-summary-rows">
        <div className="settings-summary-item">
          <div className="settings-summary-row">
            <div className="settings-summary-info">
              <span className="settings-summary-label">默认模型</span>
              <strong className="settings-summary-value">{modelSummaryText}</strong>
              <span className="settings-summary-meta">{modelSourceNote}</span>
              {modelBroken && (
                <span className="selection-option-reason">原模型已不在可用目录中，请重新选择。</span>
              )}
              {modelMissingCred && (
                <span className="selection-option-reason">所属服务尚未配置凭据，暂不可用。</span>
              )}
            </div>
            <div className="flex flex-wrap gap-2">
              {document?.model && (
                <button
                  type="button"
                  className="editor-button"
                  disabled={!document || settings.busy}
                  onClick={() => {
                    if (!document) return
                    if (effectiveEffort && !effortsFor(globalModel).includes(effectiveEffort)) {
                      setReplacement({ model: null })
                      setModelOpen(true)
                    } else {
                      setReplacement(null)
                      void settings.save({ ...document, model: null, generation: null }, 'workspace')
                    }
                  }}
                >
                  改回沿用全局
                </button>
              )}
              <button
                ref={modelBtnRef}
                type="button"
                className="editor-button settings-change-button"
                aria-expanded={isModelOpen}
                aria-controls={modelPanelId}
                aria-label={isModelOpen ? '收起项目默认模型' : '更换项目默认模型'}
                disabled={!document && !settings.error}
                onClick={() => {
                  if (isModelOpen) {
                    setReplacement(null)
                    setModelOpen(false)
                  } else {
                    setModelOpen(true)
                  }
                }}
              >
                {isModelOpen
                  ? '收起'
                  : document?.model
                    ? '更换项目模型'
                    : globalModel
                      ? '为本项目指定'
                      : '选择项目模型'}
              </button>
            </div>
          </div>

          {isModelOpen && (
            <div
              id={modelPanelId}
              className="settings-inline-picker"
              onKeyDown={event => {
                if (event.key === 'Escape') {
                  event.stopPropagation()
                  setReplacement(null)
                  setModelOpen(false)
                  modelBtnRef.current?.focus()
                }
              }}
            >
              <p className="menu-note">
                作用域：项目「{workspaceName}」（不修改全局默认）
              </p>
              {replacement && (
                <div className="selection-error-box" role="alert">
                  <p className="selection-error">
                    所选模型不支持当前生效的思考参数（{effectiveEffort ? effortLabel(effectiveEffort) : ''}）。
                  </p>
                  <div className="selection-footer-actions">
                    <button
                      type="button"
                      className="editor-button"
                      disabled={!document || settings.busy}
                      onClick={() => {
                        const inherit =
                          !replacement.model &&
                          (!inheritedEffort || effortsFor(globalModel).includes(inheritedEffort))
                        if (document) {
                          void settings.save(
                            { ...document, model: replacement.model, generation: inherit ? null : {} },
                            'workspace',
                          )
                        }
                        setReplacement(null)
                      }}
                    >
                      清除项目思考参数并更换
                    </button>
                    <button
                      type="button"
                      className="editor-button"
                      onClick={() => setReplacement(null)}
                    >
                      取消
                    </button>
                  </div>
                </div>
              )}

              <ModelSelectionPanel
                catalog={catalog}
                model={effectiveModel}
                efforts={availableEfforts}
                effort={effectiveEffort ?? ''}
                busy={!document || settings.busy || !!replacement}
                loading={settings.value === null && !settings.error}
                loadError={settings.value === null ? settings.error : ''}
                onRetryLoad={() => void settings.reload()}
                saveError={settings.value !== null ? settings.error : ''}
                listAriaLabel="项目默认模型"
                sourceLabel={document?.model ? `本项目指定（${workspaceName}）` : globalModel ? '沿用全局默认' : '全局与本项目均未指定'}
                canInherit={!!document && (document.model !== null || document.generation !== null)}
                effortLabel={effortLabel}
                inheritEffortOption={
                  canAdjustEfforts &&
                  document &&
                  (model || globalModel) &&
                  (document.generation || inheritedEffort || availableEfforts.length > 0)
                    ? {
                        label: `沿用全局思考设置${inheritedEffort ? ` · ${effortLabel(inheritedEffort)}` : ''}${
                          !canInheritEffort ? '（当前模型不支持）' : ''
                        }`,
                        selected: document.generation === null && canInheritEffort,
                        disabled: !canInheritEffort,
                        onSelect: () => {
                          void settings.save({ ...document, generation: null }, 'workspace')
                        },
                      }
                    : undefined
                }
                onSelectModel={nextModel => {
                  if (!document) return
                  if (effectiveEffort && !effortsFor(nextModel).includes(effectiveEffort)) {
                    setReplacement({ model: nextModel })
                  } else {
                    setReplacement(null)
                    void settings.save({ ...document, model: nextModel }, 'workspace')
                  }
                }}
                onSelectEffort={nextEffort => {
                  if (!document || replacement) return
                  void settings.save(
                    {
                      ...document,
                      generation: nextEffort === null ? {} : { reasoning_effort: nextEffort },
                    },
                    'workspace',
                  )
                }}
                onInherit={() => {
                  if (!document) return
                  if (effectiveEffort && !effortsFor(globalModel).includes(effectiveEffort)) {
                    setReplacement({ model: null })
                  } else {
                    setReplacement(null)
                    void settings.save({ ...document, model: null, generation: null }, 'workspace')
                  }
                }}
              />
            </div>
          )}
        </div>

        <div className="settings-summary-item">
          <div className="settings-summary-row">
            <div className="settings-summary-info">
              <span className="settings-summary-label">默认权限</span>
              <strong className="settings-summary-value">{permSummaryText}</strong>
              {permDetailText && <span className="settings-summary-meta">{permDetailText}</span>}
              {matchedPermPreset && !matchedPermPreset.available && (
                <span className="selection-option-reason">
                  {matchedPermPreset.reason || '当前权限模式不可用，请重新选择'}
                </span>
              )}
            </div>
            <button
              ref={permBtnRef}
              type="button"
              className="editor-button settings-change-button"
              aria-expanded={isPermOpen}
              aria-controls={permPanelId}
              aria-label={isPermOpen ? '收起项目默认权限' : '更换项目默认权限'}
              disabled={!document && !settings.error}
              onClick={() => setPermOpen(open => !open)}
            >
              {isPermOpen ? '收起' : '更换'}
            </button>
          </div>

          {isPermOpen && (
            <div
              id={permPanelId}
              className="settings-inline-picker"
              onKeyDown={event => {
                if (event.key === 'Escape') {
                  event.stopPropagation()
                  setPermOpen(false)
                  permBtnRef.current?.focus()
                }
              }}
            >
              <div className="workspace-permission-heading">
                <h4>权限 · 项目默认</h4>
                <span className="selection-panel-subtitle">仅应用于项目 {workspaceName} 的后续运行</span>
              </div>
              <PermissionOptionGroup
                ariaLabel="项目默认权限"
                presets={settings.permissionPresets}
                selected={document?.permission ?? null}
                effectivePermission={effectiveProjectPermission}
                loading={settings.value === null && !settings.error}
                loadError={settings.value === null ? settings.error : ''}
                onRetryLoad={() => void settings.reload()}
                busy={!document || settings.busy}
                saveError={settings.value !== null ? settings.error : ''}
                inheritOption={{
                  shortLabel: `继承全局 · ${permissionShortLabel(globalPermission, settings.permissionPresets)}`,
                  description: globalSettings?.permission
                    ? '跟随全局设置的权限模式。'
                    : '全局未单独设置，当前跟随默认本机执行模式。',
                }}
                onSelect={next => {
                  if (document) void settings.save({ ...document, permission: next }, 'workspace')
                }}
              />
            </div>
          )}
        </div>
      </div>

      <p className="settings-saved-scope" role="status">
        {hasWorkspaceOverride
          ? `已保存到 ${workspaceName}`
          : `沿用全局默认（${workspaceName} 未单独覆盖）`}
      </p>
    </section>
  )
}
