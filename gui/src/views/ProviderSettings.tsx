import { useCallback, useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { ApiError, formatApiError, type ApiClient } from '../api/client'
import type { ProviderSettingsView } from '../api/settings'
import { credentialStatusLabel, isCredentialConfigured } from '../api/types'
import type { DirtyGuard, SettingsSection } from '../state/navigation'
import { LeaveGuardDialog, useDirtyLeaveGuard } from './management/LeaveGuard'
import type { WorkspaceModelStatus } from './settings/WorkspaceModelDefaults'

const field = 'editor-input'
const button = 'editor-button'

export type SettingsTier = 'common' | 'advanced'

function providerTestFailureReason(lastTest: { error_code?: string | null }): string {
  switch (lastTest.error_code) {
    case 'auth':
      return '认证失败，请检查 API 凭据'
    case 'network':
      return '无法连接模型服务，请检查服务地址或本地服务是否启动'
    case 'timeout':
      return '连接模型服务超时，请稍后重试'
    case 'rate_limit':
      return '模型服务请求过于频繁，请稍后重试'
    case 'invalid_response':
      return '模型服务响应无效，请检查服务地址和模型配置'
    default:
      return ''
  }
}

function formatTestFailureMessage(lastTest: { error_code?: string | null }): string {
  const detail = providerTestFailureReason(lastTest)
  return detail ? `连接失败：${detail}` : '连接失败'
}

function formatProviderActionError(error: unknown, action: string): string {
  if (action !== 'test') return formatApiError(error, '保存失败')
  if (error instanceof ApiError) {
    if (error.code === 'auth') return '连接失败：认证失败，请检查 API 凭据'
    if (error.status === 0 || error.code === 'network_error' || error.code === 'invalid_response' || error.status === 404) {
      return `连接失败：${formatApiError(error, '')}`
    }
    if (error.code !== 'unknown' && error.message) {
      return error.message.startsWith('连接失败') ? error.message : `连接失败：${error.message}`
    }
  }
  return '连接失败'
}

function formatProviderLoadError(error: unknown): string {
  if (
    error instanceof ApiError &&
    (error.status === 0 ||
      error.code === 'network_error' ||
      error.code === 'invalid_response' ||
      (error.code === 'unknown' && error.status === 404))
  ) {
    return `无法读取模型设置：${formatApiError(error, '')}`
  }
  return '无法读取模型设置'
}

export function ProviderSettings({
  client,
  registerGuard,
  workspaceDefaults,
  workspaceStatus,
  hasWorkspace = false,
  onNavigate,
  onManageWorkflows,
}: {
  client: ApiClient
  registerGuard?: (guard: DirtyGuard) => () => void
  workspaceDefaults?: (catalog: ProviderSettingsView | null) => ReactNode
  workspaceStatus?: WorkspaceModelStatus | null
  hasWorkspace?: boolean
  onNavigate?: (section: SettingsSection) => void
  onManageWorkflows?: () => void
}) {
  const [value, setValue] = useState<ProviderSettingsView | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  const [testFailures, setTestFailures] = useState<Record<string, string>>({})
  const [tier, setTier] = useState<SettingsTier>('common')
  const [dirtyForms, setDirtyForms] = useState<Set<string>>(() => new Set())
  const [formResetKey, setFormResetKey] = useState(0)
  const [guardSaving, setGuardSaving] = useState(false)
  const createFormRef = useRef<HTMLFormElement | null>(null)
  const cardSavers = useRef(new Map<string, () => Promise<boolean>>())
  const registerCardSaver = useCallback((key: string, fn: (() => Promise<boolean>) | null) => {
    if (fn) cardSavers.current.set(key, fn)
    else cardSavers.current.delete(key)
  }, [])
  const dirty = dirtyForms.size > 0
  const mark = (key: string, nextDirty = true) =>
    setDirtyForms(current => {
      const next = new Set(current)
      if (nextDirty) next.add(key)
      else next.delete(key)
      return next
    })
  const { open: guardOpen, settle } = useDirtyLeaveGuard(registerGuard, dirty)
  const refresh = useCallback(() => client.providerSettings().then(setValue), [client])
  const retryLoad = useCallback(() => {
    setError('')
    return client.providerSettings().then(v => {
      setValue(v)
      setError('')
      setTestFailures({})
    })
  }, [client])
  useEffect(() => {
    let current = true
    setError('')
    client
      .providerSettings()
      .then(v => {
        if (current) {
          setValue(v)
          setError('')
        }
      })
      .catch(cause => {
        if (current) setError(formatProviderLoadError(cause))
      })
    return () => {
      current = false
    }
  }, [client])

  const clearProviderFailure = (provider?: string) => {
    if (!provider) return
    setTestFailures(current => {
      if (!(provider in current)) return current
      const next = { ...current }
      delete next[provider]
      return next
    })
  }

  async function mutate(action: string, body: Record<string, unknown>, provider?: string): Promise<boolean> {
    if (!value) return false
    setBusy(true)
    setError('')
    setNotice('')
    clearProviderFailure(provider)
    try {
      const next = await client.providerControl(
        action,
        { ...body, expected_revision: value.revision },
        provider,
      )
      window.dispatchEvent(new Event('morrow:chat-defaults-changed'))
      setValue(next)
      if (action === 'test') {
        const tested = provider ? next.providers.find(item => item.provider_id === provider) : undefined
        if (tested?.last_test?.ok === false) {
          setError(formatTestFailureMessage(tested.last_test))
          setNotice('')
          return false
        }
        setNotice('连接成功')
        return true
      }
      if (action === 'discover') {
        const existing = new Set(value.providers.find(p => p.provider_id === provider)?.models.map(m => m.model_id))
        const added = next.providers.find(p => p.provider_id === provider)?.models
          .map(m => m.model_id).filter(id => !existing.has(id)) ?? []
        setNotice(added.length ? `新增模型：${added.join('、')}。原有模型和映射已保留。` : '没有新增模型。原有模型和映射已保留。')
        return true
      }
      if (action === 'presets') {
        setNotice('已添加预设服务。填写 API Key 后可测试连接或设为全局默认。')
        return true
      }
      setNotice('设置已保存。')
      return true
    } catch (e) {
      if (action === 'model' && body.action === 'use' && !body.reset_generation &&
          e instanceof ApiError && e.details?.reason === 'incompatible_generation' &&
          window.confirm('目标模型不支持全局思考参数。切换并将全局思考参数重置为接口默认？取消将保留原设置。')) {
        return await mutate(action, {...body, reset_generation: true}, provider)
      }
      const msg = formatProviderActionError(e, action)
      setError(msg)
      if (action === 'test' && provider) {
        setTestFailures(current => ({ ...current, [provider]: msg }))
      }
      await refresh().catch(() => {})
      return false
    } finally {
      setBusy(false)
    }
  }

  async function credential(provider: string, secret: string) {
    if (!value) return false
    setBusy(true)
    setError('')
    setNotice('')
    clearProviderFailure(provider)
    try {
      await client.providerCredential(provider, secret, value.revision)
      await refresh()
      window.dispatchEvent(new Event('morrow:chat-defaults-changed'))
      setNotice('凭据已保存。')
      return true
    } catch (e) {
      setError(formatApiError(e, '凭据保存失败'))
      await refresh().catch(() => {})
      return false
    } finally {
      setBusy(false)
    }
  }

  const dirtyKeys = [...dirtyForms]
  const noProviders = value !== null && value.providers.length === 0
  const hasAdapters = (value?.adapters.length ?? 0) > 0
  const dirtyFieldSummary = (() => {
    const labels: string[] = []
    for (const key of dirtyForms) {
      if (key === 'create') {
        labels.push('新增模型服务表单')
      } else {
        const [prov, kind, extra] = key.split(':')
        if (kind === 'address') labels.push(`${prov} 服务地址`)
        else if (kind === 'credential') labels.push(`${prov} API 凭据`)
        else if (kind === 'add-model') labels.push(`${prov} 新增模型表单`)
        else if (kind === 'model') labels.push(`${prov} 模型 ${extra ?? ''} 配置`)
      }
    }
    return labels.length > 0 ? labels.join('、') : 'Provider 配置与凭据'
  })()
  const readyProviderCount = value?.providers.filter(p => isCredentialConfigured(p.credential_status) && p.models.length > 0).length ?? 0
  const activeProvider = value?.active_model
    ? value.providers.find(p => p.provider_id === value.active_model?.provider_id)
    : undefined
  const activeModelEntry = activeProvider?.models.find(
    m => m.model_id === value?.active_model?.model_id,
  )
  const activeMissing = Boolean(value?.active_model && (!activeProvider || !activeModelEntry))
  const activeMissingCred = Boolean(
    value?.active_model && activeProvider && activeModelEntry && !isCredentialConfigured(activeProvider.credential_status),
  )
  const globalActiveReady = Boolean(
    value?.active_model && activeProvider && activeModelEntry && isCredentialConfigured(activeProvider.credential_status),
  )
  const hasRequestFailure = Boolean(
    error ||
      workspaceStatus?.error ||
      Object.keys(testFailures).length > 0 ||
      value?.providers.some(p => p.last_test?.ok === false),
  )

  const submitCreateForm = async (form: HTMLFormElement): Promise<boolean> => {
    if (!hasAdapters) {
      setError('保存失败：未检测到可用接口，请重新检测。')
      return false
    }
    const data = new FormData(form)
    const providerId = String(data.get('provider') ?? '').trim()
    const adapterId = String(data.get('adapter') ?? '').trim()
    const baseUrl = String(data.get('url') ?? '').trim()
    if (!providerId || !adapterId || !baseUrl) {
      setError('保存失败：请填写完整的 Provider ID、接口类型和服务地址。')
      return false
    }
    const ok = await mutate('', {
      provider_id: providerId,
      adapter_id: adapterId,
      base_url: baseUrl,
    })
    if (ok) {
      form.reset()
      mark('create', false)
    }
    return ok
  }

  const saveDirtyForms = async () => {
    if (guardSaving || busy) return
    setGuardSaving(true)
    try {
      if (dirtyForms.has('create') && createFormRef.current) {
        const ok = await submitCreateForm(createFormRef.current)
        if (!ok) {
          settle(false)
          return
        }
      }
      for (const key of [...dirtyForms]) {
        if (key === 'create') continue
        const saver = cardSavers.current.get(key)
        if (!saver) continue
        const ok = await saver()
        if (!ok) {
          settle(false)
          return
        }
      }
      settle(true)
    } finally {
      setGuardSaving(false)
    }
  }

  const presetButtons = value && value.presets.length > 0 && (
    <div className="provider-presets-block">
      {!noProviders && <p className="settings-summary-label">预设服务</p>}
      <div className="flex flex-wrap gap-2">
        {value.presets.map(p => (
          <button
            key={p.preset_id}
            type="button"
            className={`${button}${noProviders ? ' approval-primary-action' : ''}`}
            onClick={() => void mutate('presets', { preset_id: p.preset_id })}
          >
            添加预设 {p.preset_id}
          </button>
        ))}
      </div>
    </div>
  )

  const customCreateForm = value && (
    hasAdapters ? (
      <form
        key={`create:${formResetKey}`}
        ref={createFormRef}
        className="provider-create-form u2-grid"
        onChange={() => mark('create')}
        onSubmit={e => {
          e.preventDefault()
          void submitCreateForm(e.currentTarget)
        }}
      >
        <label>
          Provider ID
          <input
            className={field}
            name="provider"
            aria-label="Provider ID"
            placeholder="例如 my-provider"
            required
            maxLength={64}
          />
        </label>
        <label>
          接口类型
          <select className={field} name="adapter" aria-label="接口类型" defaultValue={value.adapters[0]?.adapter_id}>
            {value.adapters.map(a => (
              <option key={a.adapter_id} value={a.adapter_id}>{a.adapter_id}</option>
            ))}
          </select>
        </label>
        <label className="u2-grid-full">
          服务地址
          <input
            className={field}
            name="url"
            type="url"
            aria-label="服务地址"
            placeholder="https://…/v1"
            required
          />
        </label>
        <button className={button} type="submit">
          添加自定义 Provider
        </button>
      </form>
    ) : (
      <div className="selection-error-box mt-2" role="status">
        <p className="selection-error">
          未检测到可用接口，暂时无法连接模型。
        </p>
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            className={button}
            onClick={() => void retryLoad().catch(cause => setError(formatProviderLoadError(cause)))}
          >
            重新检测
          </button>
        </div>
      </div>
    )
  )

  const addProviderSection = value && (
    <details
      className="provider-add"
      open={dirtyForms.has('create') ? true : undefined}
    >
      <summary>
        添加 Provider
        <span>{value.presets.length > 0 ? '预设或自定义' : '自定义'}</span>
      </summary>
      <fieldset disabled={busy}>
        {presetButtons}
        {value.presets.length > 0 ? (
          <details
            className="provider-custom-add mt-3"
            open={dirtyForms.has('create') ? true : undefined}
          >
            <summary>自定义接口</summary>
            {customCreateForm}
          </details>
        ) : (
          customCreateForm
        )}
      </fieldset>
    </details>
  )

  const showWorkspaceDefaults = Boolean(
    value !== null && (!noProviders || (hasAdapters && tier === 'advanced')),
  )
  const defaultsBlock = showWorkspaceDefaults ? workspaceDefaults?.(value) : null
  const showReadinessSummary = Boolean(
    value !== null && (tier === 'advanced' || hasRequestFailure),
  )

  return (
    <section className="settings-page" aria-label="模型设置">
      <div className="settings-content">
        <header className="settings-heading settings-heading-row">
          <div>
            <h2>Provider 与模型</h2>
          </div>
          <div className="settings-tier-bar" role="group" aria-label="设置显示层级">
            <button
              type="button"
              className={`editor-button${tier === 'common' ? ' is-active' : ''}`}
              aria-pressed={tier === 'common'}
              onClick={() => setTier('common')}
            >
              常用
            </button>
            <button
              type="button"
              className={`editor-button${tier === 'advanced' ? ' is-active' : ''}`}
              aria-pressed={tier === 'advanced'}
              onClick={() => setTier('advanced')}
            >
              高级
            </button>
          </div>
        </header>

        {error && (
          <p role="alert" className="text-failed">
            {error}
          </p>
        )}
        {notice && <p role="status">{notice}</p>}
        {value?.credential_store && (
          <p className="settings-summary-label" aria-label="凭据存储">
            凭据存储：
            <strong>
              {value.credential_store.backend === 'file'
                ? '本地文件'
                : value.credential_store.backend === 'keyring'
                  ? '系统凭据库'
                  : '不可用'}
              {value.credential_store.env_override ? '（环境变量覆盖）' : ''}
            </strong>
          </p>
        )}
        {showReadinessSummary && value !== null && (
          <section className="settings-summary-card provider-readiness-card" aria-label="模型就绪状态">
            <div className="provider-readiness-grid">
              <div className="provider-readiness-item">
                <span className="settings-summary-label">服务状态</span>
                <strong>
                  {value.providers.length === 0
                    ? '未连接服务'
                    : `${value.providers.length} 个服务（${readyProviderCount} 个已就绪）`}
                </strong>
              </div>
              <div className="provider-readiness-item">
                <span className="settings-summary-label">
                  {hasWorkspace ? '项目生效模型' : '全局默认模型'}
                </span>
                <strong>
                  {hasWorkspace
                    ? !showWorkspaceDefaults
                      ? '未连接服务'
                      : workspaceStatus && !workspaceStatus.loaded
                        ? '正在核对…'
                        : workspaceStatus?.ready && workspaceStatus.modelLabel
                          ? workspaceStatus.modelLabel
                          : value.providers.length > 0
                            ? `未就绪（${workspaceStatus?.reason ?? '尚未选择模型'}）`
                            : '未连接服务'
                    : globalActiveReady && value.active_model
                      ? `${value.active_model.provider_id} / ${value.active_model.model_id}`
                      : value.active_model
                        ? `未就绪：${value.active_model.provider_id} / ${value.active_model.model_id}`
                        : value.providers.length > 0
                          ? '未指定可用默认模型'
                          : '未连接服务'}
                </strong>
              </div>
              {hasRequestFailure && (
                <div className="provider-readiness-item is-failed">
                  <span className="settings-summary-label">最近状态</span>
                  <strong className="text-failed">请求失败，请检查错误或重试</strong>
                </div>
              )}
            </div>
          </section>
        )}
        {dirty && (
          <p role="status" className="settings-dirty-note">
            有未保存的配置或凭据修改；切换「常用 / 高级」不会清空已填写内容。
          </p>
        )}

        {noProviders && (
          <section className="settings-summary-card" aria-label="连接模型">
            {!hasAdapters ? (
              <div className="selection-error-box" role="status">
                <p className="selection-error">未检测到可用接口，暂时无法连接模型。</p>
                <div className="flex flex-wrap gap-2">
                  <button
                    type="button"
                    className={button}
                    onClick={() => void retryLoad().catch(cause => setError(formatProviderLoadError(cause)))}
                  >
                    重新检测
                  </button>
                </div>
              </div>
            ) : (
              <>
                <h3>选择服务</h3>
                <fieldset className="min-w-0" disabled={busy}>
                  {presetButtons}
                  {value.presets.length > 0 ? (
                    <details
                      className="provider-custom-add mt-3"
                      open={dirtyForms.has('create') ? true : undefined}
                    >
                      <summary>自定义接口</summary>
                      {customCreateForm}
                    </details>
                  ) : (
                    customCreateForm
                  )}
                </fieldset>
              </>
            )}
          </section>
        )}

        {defaultsBlock}

        {!value ? (
          error ? (
            <button
              type="button"
              className={button}
              onClick={() => void retryLoad().catch(cause => setError(formatProviderLoadError(cause)))}
            >
              重新读取设置
            </button>
          ) : (
            <p role="status">正在读取模型设置…</p>
          )
        ) : (
          <>
            {!noProviders && (
              <>
                <div className="settings-section-heading">
                  <div>
                    <h3>全局模型服务与默认</h3>
                    <span className="settings-summary-meta">
                      作用于未单独指定模型的项目
                    </span>
                  </div>
                  <span>{value.providers.length} 个 Provider</span>
                </div>

                <section className="settings-summary-card settings-global-card" aria-label="全局默认设置">
                  <div className="settings-summary-row">
                    <div className="settings-summary-info">
                      <span className="settings-summary-label">全局默认模型</span>
                      <strong className="settings-summary-value">
                        {!value.active_model
                          ? '全局未配置默认模型'
                          : activeMissing
                            ? `原模型不可用（${value.active_model.provider_id} / ${value.active_model.model_id}）`
                            : activeMissingCred
                              ? `${value.active_model.provider_id} / ${value.active_model.model_id}（待配置凭据）`
                              : `${value.active_model.provider_id} / ${value.active_model.model_id}`}
                      </strong>
                      {activeMissing && (
                        <span className="selection-option-reason">
                          原模型已不在可用目录中，请重新指定全局默认。
                        </span>
                      )}
                      {activeMissingCred && activeProvider && (
                        <span className="selection-option-reason">
                          服务 {activeProvider.provider_id} 尚未配置凭据，暂不可用。
                        </span>
                      )}
                    </div>
                    {tier === 'common' && (
                      <button
                        type="button"
                        className={button}
                        onClick={() => setTier('advanced')}
                      >
                        管理接口与诊断细节
                      </button>
                    )}
                  </div>
                </section>

                {addProviderSection}

                {value.providers.map(p => (
                  <ProviderCard
                    key={p.provider_id}
                    provider={p}
                    value={value}
                    busy={busy}
                    tier={tier}
                    dirtyKeys={dirtyKeys}
                    resetKey={formResetKey}
                    testFailure={testFailures[p.provider_id]}
                    mutate={mutate}
                    credential={credential}
                    onDirty={(form, isDirty) => mark(`${p.provider_id}:${form}`, isDirty)}
                    registerSaver={registerCardSaver}
                  />
                ))}
              </>
            )}

            {(onNavigate || onManageWorkflows) && (
              <section className="settings-links-grid u2-grid" aria-label="更多设置入口">
                {onNavigate && (
                  <div className="settings-link-card">
                    <div>
                      <strong>外观</strong>
                      <p>切换浅色、深色或跟随系统主题。</p>
                    </div>
                    <button
                      type="button"
                      className={button}
                      onClick={() => onNavigate('appearance')}
                    >
                      更改外观
                    </button>
                  </div>
                )}
                {onNavigate && hasWorkspace && (
                  <div className="settings-link-card" hidden={tier !== 'advanced'}>
                    <div>
                      <strong>Agent 预设与自定义</strong>
                      <p>配置通用助手、项目探索、代码审查及自定义 Agent。</p>
                    </div>
                    <button type="button" className={button} onClick={() => onNavigate('agents')}>
                      管理 Agent
                    </button>
                  </div>
                )}
                {onManageWorkflows && (
                  <div className="settings-link-card" hidden={tier !== 'advanced'}>
                    <div>
                      <strong>工作流模板与运行策略</strong>
                      <p>管理工作流模板、项目级与全局编排策略。</p>
                    </div>
                    <button type="button" className={button} onClick={onManageWorkflows}>
                      打开工作流模板
                    </button>
                  </div>
                )}
                {onNavigate && (
                  <div className="settings-link-card" hidden={tier !== 'advanced'}>
                    <div>
                      <strong>诊断与维护</strong>
                      <p>连接健康、备份校验与整个数据根维护操作。</p>
                    </div>
                    <button
                      type="button"
                      className={button}
                      onClick={() => onNavigate('diagnostics')}
                    >
                      打开诊断
                    </button>
                  </div>
                )}
              </section>
            )}
          </>
        )}
      </div>
      <LeaveGuardDialog
        open={guardOpen}
        title="Provider 表单有未保存内容"
        description={`离开将丢失以下未保存修改：${dirtyFieldSummary}。`}
        saveLabel="保存后离开"
        discardLabel="放弃修改"
        stayLabel="留在此页"
        onSave={() => { void saveDirtyForms() }}
        onDiscard={() => {
          setDirtyForms(new Set())
          setFormResetKey(k => k + 1)
          settle(true)
        }}
        onStay={() => settle(false)}
      />
    </section>
  )
}

export function ProviderCard({
  provider: p,
  value,
  busy,
  tier = 'advanced',
  dirtyKeys = [],
  resetKey = 0,
  testFailure,
  mutate,
  credential,
  onDirty,
  registerSaver,
}: {
  provider: ProviderSettingsView['providers'][number]
  value: ProviderSettingsView
  busy: boolean
  tier?: SettingsTier
  dirtyKeys?: string[]
  resetKey?: number
  testFailure?: string
  mutate: (action: string, body: Record<string, unknown>, provider?: string) => Promise<boolean>
  credential: (provider: string, secret: string) => Promise<boolean | void>
  onDirty?: (form: string, dirty?: boolean) => void
  registerSaver?: (key: string, fn: (() => Promise<boolean>) | null) => void
}) {
  const [secret, setSecret] = useState('')
  const [remove, setRemove] = useState(false)
  const addressFormRef = useRef<HTMLFormElement | null>(null)
  const addModelFormRef = useRef<HTMLFormElement | null>(null)
  const secretRef = useRef(secret)
  secretRef.current = secret
  useEffect(() => {
    if (resetKey > 0) setSecret('')
  }, [resetKey])
  const saveAddress = useCallback(async (form: HTMLFormElement | null, trim = false) => {
    if (!form) return true
    const raw = String(new FormData(form).get('url') ?? '')
    const base_url = trim ? raw.trim() : raw
    if (trim && !base_url) return false
    const ok = await mutate('configure', { base_url }, p.provider_id)
    if (ok) onDirty?.('address', false)
    return ok
  }, [mutate, p.provider_id, onDirty])

  const saveSecretValue = useCallback(async (raw: string, trim = false) => {
    const val = trim ? raw.trim() : raw
    if (trim && !val) return false
    const ok = await credential(p.provider_id, val)
    if (ok) {
      setSecret('')
      onDirty?.('credential', false)
    }
    return Boolean(ok)
  }, [credential, p.provider_id, onDirty])

  const saveAddedModel = useCallback(async (form: HTMLFormElement | null, requireId = false) => {
    if (!form) return true
    const data = new FormData(form)
    const modelId = String(data.get('model') ?? '').trim()
    if (requireId && !modelId) return false
    const ok = await mutate(
      'models',
      {
        model_id: requireId ? modelId : data.get('model'),
        api_model_id: data.get('api') || null,
        capabilities: {
          reasoning_efforts: data.getAll('reasoning'),
          input_types: data.get('images') ? ['text', 'image'] : ['text'],
        },
      },
      p.provider_id,
    )
    if (ok) {
      form.reset()
      onDirty?.('add-model', false)
    }
    return ok
  }, [mutate, p.provider_id, onDirty])

  useEffect(() => {
    if (!registerSaver) return
    const addrKey = `${p.provider_id}:address`
    const credKey = `${p.provider_id}:credential`
    const modelKey = `${p.provider_id}:add-model`
    registerSaver(addrKey, () => saveAddress(addressFormRef.current, true))
    registerSaver(credKey, () => saveSecretValue(secretRef.current, true))
    registerSaver(modelKey, () => saveAddedModel(addModelFormRef.current, true))
    return () => {
      registerSaver(addrKey, null)
      registerSaver(credKey, null)
      registerSaver(modelKey, null)
    }
  }, [registerSaver, p.provider_id, saveAddress, saveSecretValue, saveAddedModel])
  const efforts = value.adapters.find(a => a.adapter_id === p.adapter)?.reasoning_efforts ?? []
  const active = value.active_model?.provider_id === p.provider_id

  const credentialUsable = isCredentialConfigured(p.credential_status)
  const needsSetupOrFix =
    !credentialUsable || p.last_test?.ok === false || p.models.length === 0
  const prefix = `${p.provider_id}:`
  const hasAddressDirty = dirtyKeys.includes(`${prefix}address`)
  const hasCredentialDirty = dirtyKeys.includes(`${prefix}credential`)
  const hasAddModelDirty = dirtyKeys.includes(`${prefix}add-model`)
  const hasModelDirty = (modelId: string) => dirtyKeys.includes(`${prefix}model:${modelId}`)
  const showConnectionFields =
    tier === 'advanced' || needsSetupOrFix || hasAddressDirty || hasCredentialDirty

  function saveCredential(e: FormEvent) {
    e.preventDefault()
    void saveSecretValue(secret)
  }

  return (
    <fieldset disabled={busy} className="provider-card" aria-label={p.provider_id}>
      <div className="provider-card-heading">
        <div>
          <h3>{p.provider_id}</h3>
          {tier === 'advanced' && <p>{p.adapter}</p>}
        </div>
        <span className={`provider-badge ${credentialUsable ? 'is-ready' : ''}`}>
          {credentialStatusLabel(p.credential_status)}
        </span>
      </div>

      <section className="provider-connection" aria-label={`${p.provider_id} 连接配置`}>
        <form
          ref={addressFormRef}
          className="provider-field-row"
          key={`${p.base_url}:${resetKey}`}
          hidden={!showConnectionFields && !hasAddressDirty}
          onChange={() => onDirty?.('address')}
          onSubmit={e => {
            e.preventDefault()
            void saveAddress(e.currentTarget)
          }}
        >
          <label>
            服务地址
            <input
              className={field}
              name="url"
              aria-label={`${p.provider_id} 服务地址`}
              defaultValue={p.base_url}
              type="url"
              required
            />
          </label>
          <button className={button}>保存地址</button>
        </form>

        <form
          className="provider-field-row"
          hidden={!showConnectionFields && !hasCredentialDirty}
          onSubmit={saveCredential}
        >
          <label>
            API 凭据
            <input
              className={field}
              aria-label={`${p.provider_id} 凭据`}
              placeholder={
                credentialUsable ? '输入新凭据以替换已保存的凭据' : '输入 API Key'
              }
              type="password"
              autoComplete="new-password"
              value={secret}
              onChange={e => {
                setSecret(e.target.value)
                onDirty?.('credential', !!e.target.value)
              }}
              required
              maxLength={16384}
            />
          </label>
          <button className={button}>保存凭据</button>
        </form>

        <div className="provider-actions">
          <button
            type="button"
            className={button}
            disabled={!credentialUsable || !p.models.length}
            onClick={() => void mutate('test', {}, p.provider_id)}
          >
            测试连接
          </button>
          <button
            type="button"
            className={button}
            hidden={tier !== 'advanced' && p.models.length > 0 && credentialUsable}
            disabled={
              !credentialUsable ||
              !value.adapters.find(a => a.adapter_id === p.adapter)?.discovery
            }
            onClick={() => void mutate('discover', {}, p.provider_id)}
          >
            发现模型
          </button>
          <button
            type="button"
            className={button}
            hidden={tier !== 'advanced' && !remove}
            disabled={active}
            onClick={() => setRemove(true)}
          >
            移除 Provider
          </button>
          {remove && (
            <span>
              移除 {p.provider_id}？未检查全部项目和会话。引用此服务的项目和会话需要重新选择模型。{' '}
              <button
                type="button"
                className={button}
                onClick={() => void mutate('remove', {}, p.provider_id)}
              >
                确认移除
              </button>{' '}
              <button type="button" className={button} onClick={() => setRemove(false)}>
                取消
              </button>
            </span>
          )}
        </div>

        {p.last_test?.model_id && <p className="provider-test-note">上次测试模型：{p.last_test.model_id} · {p.last_test.tested_at && new Date(p.last_test.tested_at).toLocaleString()}</p>}
        {testFailure ? (
          <p role="status" className="provider-test-note text-failed">
            最近测试：{testFailure}
          </p>
        ) : p.last_test ? (
          p.last_test.ok ? (
            <p className="provider-test-note is-ok">最近测试：连接成功</p>
          ) : (
            <p role="status" className="provider-test-note text-failed">
              最近测试：{formatTestFailureMessage(p.last_test)}
            </p>
          )
        ) : (
          <p className="provider-test-note">尚未测试连接</p>
        )}
      </section>

      <div className="settings-section-heading provider-model-heading">
        <h4>模型</h4>
        <span>{p.models.length} 个模型</span>
      </div>
      <ul className="provider-model-list">
        {p.models.map(m => {
          const selected = active && value.active_model?.model_id === m.model_id
          const showModelAdvanced = tier === 'advanced' || hasModelDirty(m.model_id)
          return (
            <li key={m.model_id} className="provider-model">
              <div className="provider-model-identity">
                <strong>{m.model_id}</strong>
                {tier === 'advanced' && (
                  <span>
                    {m.model_id} → {m.api_model_id}
                  </span>
                )}
                {selected && <small className="provider-badge">全局默认</small>}
              </div>
              <div className="provider-model-actions">
                <button
                  type="button"
                  className={button}
                  disabled={selected}
                  onClick={() =>
                    void mutate('model', { action: 'use', model_id: m.model_id }, p.provider_id)
                  }
                >
                  设为全局默认
                </button>
                <button
                  type="button"
                  className={button}
                  hidden={tier !== 'advanced'}
                  disabled={selected}
                  onClick={() =>
                    window.confirm(`移除 ${p.provider_id}/${m.model_id}？未检查全部项目和会话。引用此模型的项目和会话需要重新选择模型。`) &&
                    void mutate('model', { action: 'remove', model_id: m.model_id }, p.provider_id)
                  }
                  aria-label={`移除模型 ${m.model_id}`}
                >
                  移除
                </button>
              </div>
              <details className="model-capabilities" hidden={!showModelAdvanced}>
                <summary>配置模型映射与能力</summary>
                <form
                  className="model-capability-form"
                  onChange={() => onDirty?.(`model:${m.model_id}`)}
                  onSubmit={event => {
                    event.preventDefault()
                    const data = new FormData(event.currentTarget)
                    void mutate(
                      'configure-model',
                      {
                        model_id: m.model_id,
                        api_model_id: data.get('api'),
                        capabilities: {
                          ...m.capabilities,
                          reasoning_efforts: data.getAll('reasoning'),
                          input_types: data.get('images') ? ['text', 'image'] : ['text'],
                        },
                      },
                      p.provider_id,
                    ).then(ok => {
                      if (ok) onDirty?.(`model:${m.model_id}`, false)
                    })
                  }}
                >
                  <label>
                    API 模型 ID
                    <input
                      className={field}
                      name="api"
                      aria-label={`${m.model_id} API 映射`}
                      defaultValue={m.api_model_id}
                      required
                    />
                  </label>
                  <div className="capability-choices">
                    {efforts.map(e => (
                      <label key={e}>
                        <input
                          type="checkbox"
                          name="reasoning"
                          value={e}
                          defaultChecked={((m.capabilities?.reasoning_efforts ?? []) as string[]).includes(
                            e,
                          )}
                        />{' '}
                        {e}
                      </label>
                    ))}
                  </div>
                  <label className="capability-checkbox">
                    <input
                      type="checkbox"
                      name="images"
                      defaultChecked={((m.capabilities?.input_types ?? []) as string[]).includes(
                        'image',
                      )}
                    />{' '}
                    此模型支持图像输入（按服务文档确认）
                  </label>
                  <button className={button}>保存模型配置</button>
                </form>
              </details>
            </li>
          )
        })}
      </ul>
      <details
        className="provider-add-model"
        hidden={tier === 'common' && p.models.length > 0 && !hasAddModelDirty}
        open={p.models.length === 0 ? true : undefined}
      >
        <summary>添加模型</summary>
        <form
          ref={addModelFormRef}
          key={`add-model:${resetKey}`}
          className="provider-model-form u2-grid"
          onChange={() => onDirty?.('add-model')}
          onSubmit={e => {
            e.preventDefault()
            void saveAddedModel(e.currentTarget)
          }}
        >
          <label>
            模型名称
            <input
              className={field}
              name="model"
              aria-label={`${p.provider_id} 模型名称`}
              placeholder="例如 deepseek-v4-flash"
              required
              maxLength={128}
            />
          </label>
          <label>
            API 模型 ID
            <input
              className={field}
              name="api"
              aria-label={`${p.provider_id} API 模型 ID`}
              placeholder="可选，默认使用模型名称"
              maxLength={256}
            />
          </label>
          {efforts.length > 0 && (
            <fieldset className="capability-choices u2-grid-full">
              <legend>支持的思考选项 · 按服务文档确认</legend>
              {efforts.map(e => (
                <label key={e} className="text-xs">
                  <input type="checkbox" name="reasoning" value={e} /> {e}
                </label>
              ))}
            </fieldset>
          )}
          <label className="capability-checkbox u2-grid-full">
            <input type="checkbox" name="images" /> 此模型支持图像输入（按服务文档确认）
          </label>
          <button className={button}>添加模型</button>
        </form>
      </details>
    </fieldset>
  )
}
