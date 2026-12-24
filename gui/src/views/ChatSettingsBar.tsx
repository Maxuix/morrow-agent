import { useCallback, useEffect, useMemo, useRef, useState, type RefObject } from 'react'
import type { ApiClient } from '../api/client'
import type { ChatPermissionsView, ChatSettings, ChatSettingsView, ComputerWindowSelection, ProviderSettingsView } from '../api/settings'
import type { ModelRefWire } from '../api/types'
import { isCredentialConfigured } from '../api/types'
import { approvalScopeLabel, notifyPermissionChanged } from '../state/approvalDecision'
import { ComposerSelectionShell, ModelSelectionPanel, PermissionOptionGroup } from './chat/ComposerSelectionArea'
import { type ComposerSelectionController, useComposerSelection } from './chat/useComposerSelection'
import { ComputerUseControl } from './ComputerUseControl'
import { DesktopRuntimeNotice } from './DesktopRuntimeNotice'
import {
  formatModelCompactLabel,
  formatPermissionTrigger,
  modelSourceDisplay,
  type ActiveTaskBindingInfo,
} from './lib/composerSelection'
import { commandId } from './lib/editor'

/** Everything the composer's permission and model controls need. */
export interface ChatSettingsState {
  value: ChatSettingsView | null
  catalog: ProviderSettingsView | null
  busy: boolean
  error: string
  ready: boolean
  active: boolean
  model: ModelRefWire | null
  efforts: string[]
  effort: string
  permission: ChatSettings['permission'] | null
  permissionPresets: ChatSettingsView['permission_presets']
  reload: () => Promise<ChatSettingsView | null>
  save: (settings: ChatSettings, scope?: 'session' | 'workspace' | 'global') => Promise<boolean | void>
}

export interface ChatPermissionsState {
  permissions: ChatPermissionsView | null
  permissionError: string
  permissionBusy: string | null
  loadPermissions: () => Promise<void>
  revoke: (kind: 'grant' | 'session_scope', subjectId: string, revision: number) => Promise<void>
}

/**
 * Loads and saves chat settings for one session; the composer renders the
 * result through unified selection panels, never overlaying the textarea.
 */
export function useChatSettings({client, workspace, session, active, snapshot, onReady, onImages, onPermission}: {
  client: ApiClient; workspace: string; session: string | null; active: boolean
  snapshot?: ChatSettingsView
  onReady?: (ready: boolean) => void
  onImages?: (supported: boolean) => void
  onPermission: (permission: ChatSettings['permission'] | null) => void
}): ChatSettingsState {
  const [value, setValue] = useState<ChatSettingsView | null>(null)
  const [catalog, setCatalog] = useState<ProviderSettingsView | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const binding = useMemo((): {
    active: boolean; pending: Promise<ChatSettingsView | null> | null
    loaded: ChatSettingsView | null; saving: boolean
  } => ({active:false, pending:null, loaded:null, saving:false}), [client, workspace, session])
  const load = useCallback(() => {
    if (binding.pending) return binding.pending
    // Defer the request so a discarded StrictMode setup never starts a load.
    const pending = Promise.resolve().then(async () => {
      if (!binding.active || binding.pending !== pending) return null
      try {
        const [view, providers] = await Promise.all([client.chatSettings(workspace, session), client.providerSettings()])
        if (!binding.active || binding.pending !== pending) return null
        binding.loaded = view
        setValue(view)
        setCatalog(providers)
        setError('')
        return view
      } catch {
        if (binding.active && binding.pending === pending) setError('无法读取会话设置')
        return null
      }
    }).finally(() => {
      if (binding.pending === pending) binding.pending = null
    })
    binding.pending = pending
    return pending
  }, [binding, client, workspace, session])
  useEffect(() => {
    binding.active = true
    setValue(null)
    setCatalog(null)
    setBusy(false)
    setError('')
    const reload = () => {void load()}
    reload()
    window.addEventListener('focus', reload)
    window.addEventListener('morrow:chat-defaults-changed', reload)
    return () => {
      binding.active = false
      binding.pending = null
      window.removeEventListener('focus', reload)
      window.removeEventListener('morrow:chat-defaults-changed', reload)
    }
  }, [binding, load])
  const globalRevision = snapshot?.documents.global.revision
  const workspaceRevision = snapshot?.documents.workspace.revision
  const sessionRevision = snapshot?.documents.session.revision
  useEffect(() => {
    if (globalRevision === undefined || workspaceRevision === undefined || sessionRevision === undefined) return
    const needsLoad = (view: ChatSettingsView) => view.documents.global.revision < globalRevision ||
      view.documents.workspace.revision < workspaceRevision || view.documents.session.revision < sessionRevision
    if (binding.loaded && !needsLoad(binding.loaded)) return
    const pending = binding.pending
    if (!pending) void load()
    else void pending.then(view => {
      if (binding.active && view && binding.loaded && needsLoad(binding.loaded)) void load()
    })
  }, [binding, load, globalRevision, workspaceRevision, sessionRevision])
  const model = value?.effective.model ?? null
  const selected = catalog?.providers.find(p => p.provider_id === model?.provider_id)
  const selectedModel = selected?.models.find(m => m.model_id === model?.model_id)
  const efforts = selectedModel?.effective_capabilities?.reasoning_efforts ?? []
  const images = selectedModel?.effective_capabilities?.input_types.includes('image') ?? false
  useEffect(() => onImages?.(images), [images, onImages])
  const effort = value?.effective.generation?.reasoning_effort ?? ''
  const permission = value?.effective.permission ?? null
  const permissionPresets = value?.permission_presets ?? []
  const permissionAvailable = permissionPresets.some(p => p.preset === permission && p.available)
  const ready = permissionAvailable && (!effort || efforts.includes(effort)) && isCredentialConfigured(selected?.credential_status) && !!selectedModel
  useEffect(() => onReady?.(ready && !busy), [ready, busy, onReady])
  useEffect(() => onPermission(permission), [permission, onPermission])
  const save = useCallback(async (settings: ChatSettings, scope: 'session' | 'workspace' | 'global' = 'session') => {
    if (!value || !binding.active || binding.saving) return false
    binding.saving = true
    binding.pending = null
    setBusy(true)
    setError('')
    try {
      const next = await client.saveChatSettings(workspace, session, scope, settings, value.documents[scope].revision)
      if (binding.active) {
        binding.pending = null
        binding.loaded = next
        setValue(next)
        setError('')
      }
      if (scope !== 'session') window.dispatchEvent(new Event('morrow:chat-defaults-changed'))
      return true
    } catch (e) {
      if (binding.active) {
        await load()
        if (binding.active) setError(e instanceof Error ? e.message : '设置保存失败')
      }
      return false
    } finally {
      binding.saving = false
      if (binding.active) setBusy(false)
    }
  }, [binding, client, workspace, session, value, load])
  return {value, catalog, busy, error, ready, active, model, efforts, effort, permission, permissionPresets, reload: load, save}
}

export function useChatPermissions({
  client,
  workspace,
  session,
  open,
  activeAgentRunId,
}: {
  client?: ApiClient
  workspace?: string
  session?: string
  open: boolean
  activeAgentRunId?: string | null
}): ChatPermissionsState {
  const [permissions, setPermissions] = useState<ChatPermissionsView | null>(null)
  const [permissionError, setPermissionError] = useState('')
  const [permissionBusy, setPermissionBusy] = useState<string | null>(null)
  const loadTicket = useRef(0)
  const revokeCommands = useRef(new Map<string, string>())
  const canLoad = client !== undefined && !!workspace && !!session

  const loadPermissions = useCallback(async () => {
    if (!client || !workspace || !session) return
    const ticket = ++loadTicket.current
    try {
      const params = activeAgentRunId ? {run_id: activeAgentRunId} : {}
      const view = activeAgentRunId
        ? await client.chatPermissions(workspace, session, params)
        : await client.chatPermissions(workspace, session)
      const items = [...view.session_scopes.items]
      let cursor = view.session_scopes.next_cursor
      const seen = new Set<string>()
      while (cursor && ticket === loadTicket.current) {
        if (seen.has(cursor)) throw new Error('重复的授权分页')
        seen.add(cursor)
        const page = await client.chatPermissions(workspace, session, {...params, scope_cursor: cursor})
        items.push(...page.session_scopes.items)
        cursor = page.session_scopes.next_cursor
      }
      if (ticket === loadTicket.current) {
        setPermissions({...view, session_scopes: {items, next_cursor: null}})
        setPermissionError('')
      }
    } catch {
      if (ticket === loadTicket.current) setPermissionError('授权状态读取失败，请重试。')
    }
  }, [client, session, workspace, activeAgentRunId])

  useEffect(() => {
    if (!canLoad) return
    const reload = () => void loadPermissions()
    window.addEventListener('morrow:permission-changed', reload)
    return () => window.removeEventListener('morrow:permission-changed', reload)
  }, [canLoad, loadPermissions])

  useEffect(() => {
    if (canLoad && (open || !!activeAgentRunId)) void loadPermissions()
  }, [canLoad, open, activeAgentRunId, loadPermissions])

  const revoke = useCallback(
    async (kind: 'grant' | 'session_scope', subjectId: string, revision: number) => {
      if (!client || !workspace || !session || permissionBusy !== null) return
      const key = `${kind}:${subjectId}`
      const stableCommand = revokeCommands.current.get(key) ?? commandId(`revoke_${kind}`)
      revokeCommands.current.set(key, stableCommand)
      setPermissionBusy(key)
      setPermissionError('')
      try {
        await client.revokeChatPermission(workspace, session, {
          command_id: stableCommand,
          kind,
          subject_id: subjectId,
          expected_revision: revision,
        })
        notifyPermissionChanged()
        await loadPermissions()
      } catch (error) {
        if (typeof error === 'object' && error !== null && 'status' in error && (error as {status?: number}).status === 409) {
          await loadPermissions()
        } else {
          setPermissionError('撤销结果暂时未知；可再次点击使用同一请求核对。')
        }
      } finally {
        setPermissionBusy(null)
      }
    },
    [client, workspace, session, permissionBusy, loadPermissions],
  )

  return { permissions, permissionError, permissionBusy, loadPermissions, revoke }
}

export function ChatSettingsLoadError({settings}: {settings: ChatSettingsState}) {
  const [retrying, setRetrying] = useState(false)
  if (settings.value !== null || !settings.error) return null
  return <p role="alert" className="text-sm text-failed">
    {settings.error}{' '}
    <button type="button" className="editor-button" disabled={retrying} onClick={async () => {
      setRetrying(true)
      try { await settings.reload() } finally { setRetrying(false) }
    }}>{retrying ? '重试中…' : '重试'}</button>
  </p>
}

/** 常见思考程度的短标签；未声明支持时入口整体隐藏。 */
export function effortLabel(effort: string): string {
  return ({minimal: '最低', low: '低', medium: '中', high: '高'} as Record<string, string>)[effort] ?? effort
}

const ShieldIcon = () => <svg width="13" height="13" viewBox="0 0 14 14" fill="none" aria-hidden="true"><path d="M7 1.5 12 3.4v3.2c0 2.9-2.05 5.2-5 6-2.95-.8-5-3.1-5-6V3.4L7 1.5Z" stroke="currentColor" strokeWidth="1.3" strokeLinejoin="round"/></svg>
const CaretIcon = () => <svg width="9" height="9" viewBox="0 0 10 10" fill="none" aria-hidden="true"><path d="m2 3.5 3 3 3-3" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round"/></svg>

export function ChatPermissionTrigger({
  triggerRef,
  permission,
  presets,
  open,
  regionId,
  scopePrefix = '权限',
  hostAllowed = false,
  unavailable = false,
  title = '会话权限预设与授权',
  onToggle,
}: {
  triggerRef?: RefObject<HTMLButtonElement | null>
  permission: ChatSettings['permission'] | null
  presets: ChatSettingsView['permission_presets']
  open: boolean
  regionId?: string
  scopePrefix?: string
  hostAllowed?: boolean
  unavailable?: boolean
  title?: string
  onToggle: () => void
}) {
  const display = formatPermissionTrigger(permission, presets, { scopePrefix, hostAllowed })
  return (
    <div className="composer-permission">
      <button
        ref={triggerRef}
        type="button"
        className={`composer-permission-trigger editor-button${open ? ' is-open' : ''}`}
        aria-expanded={open}
        aria-controls={open ? regionId : undefined}
        aria-label={display.ariaLabel}
        title={title}
        onClick={onToggle}
      >
        {unavailable && <span className="model-warning-dot" aria-label="权限配置不可用" />}
        <ShieldIcon />
        <span className="permission-label">{display.label}</span>
        {display.riskSummary && (
          <span className="permission-risk-summary">· {display.riskSummary}</span>
        )}
        <CaretIcon />
      </button>
    </div>
  )
}

export function ChatPermissionBody({
  settings,
  client,
  workspace,
  session,
  permissionsState,
  hostAllowed = false,
  onHostAllowedChange,
  computerSelection,
  onComputerSelectionChange,
  computerDisabled,
  pendingApprovalsCount = 0,
  onScrollToApprovals,
  focusAuthSignal = 0,
  onCloseAfterSelect,
}: {
  settings: ChatSettingsState
  client?: ApiClient
  workspace?: string
  session?: string
  permissionsState: ChatPermissionsState
  hostAllowed?: boolean
  onHostAllowedChange?: (allowed: boolean) => void
  computerSelection?: ComputerWindowSelection | null
  onComputerSelectionChange?: (value: ComputerWindowSelection | null) => void
  computerDisabled?: boolean
  pendingApprovalsCount?: number
  onScrollToApprovals?: () => void
  focusAuthSignal?: number
  onCloseAfterSelect?: () => void
}) {
  const authRef = useRef<HTMLDivElement | null>(null)
  const canLoad = client !== undefined && !!workspace && !!session
  const { permissions, permissionError, permissionBusy, loadPermissions, revoke } = permissionsState

  useEffect(() => {
    if (focusAuthSignal > 0 && authRef.current) {
      authRef.current.focus()
      if (typeof authRef.current.scrollIntoView === 'function') {
        authRef.current.scrollIntoView({ block: 'nearest' })
      }
    }
  }, [focusAuthSignal])

  const activeGrants = permissions?.grants.filter(grant => grant.status === 'active') ?? []
  const scopes = permissions?.session_scopes.items ?? []

  return (
    <>
      <PermissionOptionGroup
        ariaLabel="会话权限"
        presets={settings.permissionPresets}
        selected={settings.permission}
        loading={settings.value === null && !settings.error}
        loadError={settings.value === null ? settings.error : ''}
        onRetryLoad={() => void settings.reload()}
        busy={settings.busy}
        saveError={settings.value !== null ? settings.error : ''}
        onSelect={async preset => {
          if (!settings.value) return
          if (preset === settings.permission) {
            if (preset !== 'full-access-manual') onCloseAfterSelect?.()
            return
          }
          const ok = await settings.save({ ...settings.value.documents.session.settings, permission: preset })
          if (ok !== false && preset !== 'full-access-manual') {
            onCloseAfterSelect?.()
          }
        }}
      />

      {settings.active && (
        <p className="selection-status-note">
          更改用于后续新消息；正在运行或待恢复的原任务仍保留原权限设置。
        </p>
      )}

      {(canLoad || settings.permission === 'full-access-manual') && (
        <div ref={authRef} tabIndex={-1} className="permission-live-state" aria-label="管理授权">
          <div className="permission-auth-header">
            <span className="permission-section-heading">管理授权</span>
            {canLoad && (
              <button
                type="button"
                className="exec-link"
                disabled={permissionBusy !== null}
                onClick={() => void loadPermissions()}
              >
                刷新授权状态
              </button>
            )}
          </div>

          {pendingApprovalsCount > 0 && (
            <div className="permission-scope-group">
              <div className="permission-section-heading">待审批</div>
              <p className="menu-note">当前会话有 {pendingApprovalsCount} 项操作等待审批。</p>
              {onScrollToApprovals && (
                <button type="button" className="exec-link" onClick={onScrollToApprovals}>
                  查看待审批操作
                </button>
              )}
            </div>
          )}

          {settings.permission === 'full-access-manual' && (
            <div className="permission-host-control">
              <div className="permission-section-heading">本次运行授权</div>
              <label>
                <input
                  type="checkbox"
                  checked={hostAllowed}
                  disabled={settings.busy}
                  onChange={event => onHostAllowedChange?.(event.target.checked)}
                />{' '}
                允许本次运行使用 Host
              </label>
              <p className="menu-note">
                最长 15 分钟；Host 可访问用户文件、网络和凭据，每条命令仍需单独审批。
              </p>
            </div>
          )}

          {client && workspace && session && (
            <ComputerUseControl
              client={client}
              workspace={workspace}
              session={session}
              modelKey={JSON.stringify(settings.model)}
              permission={settings.permission}
              disabled={computerDisabled || settings.busy}
              selection={computerSelection}
              onSelectionChange={onComputerSelectionChange}
            />
          )}

          {canLoad && (
            <>
              <div className="permission-section-heading">当前运行授权</div>
              {permissions?.desktop_runtime && <DesktopRuntimeNotice status={permissions.desktop_runtime} />}
              {activeGrants.length === 0 && <p className="menu-note">暂无活动运行授权。</p>}
              {activeGrants.map(grant => (
                <div className="permission-receipt" key={grant.grant_id}>
                  <span>
                    {grant.capabilities
                      .map(
                        capability =>
                          ({ computer_use_host: '桌面窗口', unconfined_host_process: 'Shell Host' } as Record<string, string>)[
                            capability
                          ] ?? capability,
                      )
                      .join('、')}{' '}
                    · 到期 {new Date(grant.expires_at).toLocaleString()}
                  </span>
                  {grant.computer_use && (
                    <p className="menu-note">
                      应用：{grant.computer_use.apps.join('、')} ·{' '}
                      {`${grant.computer_use.window_count} 个选中窗口`}{' '}
                      ·{grant.computer_use.operations.includes('action') ? '观察与操作' : '仅观察'} ·
                      {grant.computer_use.delivery === 'foreground' ? '前台投递' : '后台投递'} ·
                      {grant.computer_use.image_share === 'none' ? '不分享图像' : '分享受控窗口图像'}
                    </p>
                  )}
                  <button
                    type="button"
                    className="exec-link"
                    disabled={permissionBusy !== null}
                    onClick={() => void revoke('grant', grant.grant_id, grant.row_version)}
                  >
                    撤销此授权
                  </button>
                </div>
              ))}
              <div className="permission-section-heading">本会话范围授权</div>
              {scopes.length === 0 && <p className="menu-note">暂无会话范围授权。</p>}
              {scopes.map(scope => (
                <div className="permission-receipt" key={`${scope.scope}:${scope.approval_id}`}>
                  <span>{approvalScopeLabel(scope.scope)}</span>
                  <button
                    type="button"
                    className="exec-link"
                    disabled={permissionBusy !== null}
                    onClick={() => void revoke('session_scope', scope.approval_id, scope.revision)}
                  >
                    撤销此授权
                  </button>
                </div>
              ))}
              {permissionError && (
                <p role="alert" className="menu-error">
                  {permissionError}
                </p>
              )}
            </>
          )}
        </div>
      )}
    </>
  )
}

/** Standalone wrapper preserving `ChatPermissionControl` for isolated tests & embeds. */
export function ChatPermissionControl({
  settings,
  client,
  workspace,
  session,
  focusSignal = 0,
  hostAllowed = false,
  onHostAllowedChange,
  computerSelection,
  onComputerSelectionChange,
  computerDisabled,
  selection: externalSelection,
}: {
  settings: ChatSettingsState
  client?: ApiClient
  workspace?: string
  session?: string
  focusSignal?: number
  computerSelection?: ComputerWindowSelection | null
  onComputerSelectionChange?: (value: ComputerWindowSelection | null) => void
  computerDisabled?: boolean
  hostAllowed?: boolean
  onHostAllowedChange?: (allowed: boolean) => void
  selection?: ComposerSelectionController
}) {
  const localSelection = useComposerSelection()
  const selection = externalSelection ?? localSelection
  const isOpen = selection.activePanel === 'permission'
  const permissionsState = useChatPermissions({
    client,
    workspace,
    session,
    open: isOpen || focusSignal > 0,
  })
  const lastFocusSignal = useRef(0)
  useEffect(() => {
    if (focusSignal > 0 && focusSignal !== lastFocusSignal.current) {
      lastFocusSignal.current = focusSignal
      selection.open('permission')
      void permissionsState.loadPermissions()
    }
  }, [focusSignal, selection, permissionsState])

  const unavailable =
    !!settings.value &&
    !!settings.permission &&
    !settings.permissionPresets.some(p => p.preset === settings.permission && p.available)

  return (
    <div className="composer-permission-wrap">
      <ChatPermissionTrigger
        triggerRef={selection.permissionTriggerRef}
        permission={settings.permission}
        presets={settings.permissionPresets}
        open={isOpen}
        regionId={selection.regionId}
        hostAllowed={hostAllowed}
        unavailable={unavailable}
        onToggle={() => selection.toggle('permission')}
      />
      {!externalSelection && isOpen && (
        <ComposerSelectionShell
          selection={selection}
          title="权限 · 当前会话"
          align="left"
        >
          <ChatPermissionBody
            settings={settings}
            client={client}
            workspace={workspace}
            session={session}
            permissionsState={permissionsState}
            hostAllowed={hostAllowed}
            onHostAllowedChange={onHostAllowedChange}
            computerSelection={computerSelection}
            onComputerSelectionChange={onComputerSelectionChange}
            computerDisabled={computerDisabled}
            focusAuthSignal={focusSignal}
            onCloseAfterSelect={() => selection.close({ restoreFocus: 'trigger' })}
          />
        </ComposerSelectionShell>
      )}
    </div>
  )
}

export function ChatModelTrigger({
  triggerRef,
  model,
  catalog,
  effort,
  efforts,
  ready,
  loaded,
  open,
  regionId,
  ariaLabelPrefix = '模型与思考程度',
  title = '模型与思考程度',
  onToggle,
}: {
  triggerRef?: RefObject<HTMLButtonElement | null>
  model: ModelRefWire | null
  catalog: ProviderSettingsView | null
  effort: string
  efforts: string[]
  ready: boolean
  loaded: boolean
  open: boolean
  regionId?: string
  ariaLabelPrefix?: string
  title?: string
  onToggle: () => void
}) {
  const providers = catalog?.providers ?? []
  const selectedProvider = model ? providers.find(p => p.provider_id === model.provider_id) : undefined
  const selectedModel = model ? selectedProvider?.models.find(m => m.model_id === model.model_id) : undefined
  const modelMissing = loaded && catalog !== null && model !== null && (!selectedProvider || !selectedModel)
  const credentialMissing = loaded && catalog !== null && model !== null && Boolean(selectedProvider && selectedModel && !isCredentialConfigured(selectedProvider.credential_status))
  const modelUnavailable = modelMissing || credentialMissing
  const effortUnsupported = !modelUnavailable && Boolean(effort && !efforts.includes(effort))
  const showEffort = efforts.length > 0 && !modelUnavailable
  const compactLabel = formatModelCompactLabel(model, catalog)
  const fullIdentity = model ? `${model.provider_id} / ${model.model_id}` : '选择模型'
  const displayLabel = modelMissing
    ? (providers.length === 0 ? '原模型不可用' : `不可用：${compactLabel}`)
    : credentialMissing
      ? '待配置凭据'
      : compactLabel
  const buttonAriaLabel = modelMissing
    ? `${ariaLabelPrefix}：原模型 ${fullIdentity} 不可用`
    : credentialMissing
      ? `${ariaLabelPrefix}：${fullIdentity}（缺少凭据）`
      : effortUnsupported
        ? `${ariaLabelPrefix}：${fullIdentity}（思考参数不可用）`
        : `${ariaLabelPrefix}：${fullIdentity}`
  const nameTitle = model
    ? modelMissing
      ? `原模型不可用：${fullIdentity}`
      : credentialMissing
        ? `所属服务缺少凭据：${fullIdentity}`
        : fullIdentity
    : '尚未选择模型'
  return (
    <div className="composer-model">
      <button
        ref={triggerRef}
        type="button"
        className={`composer-model-trigger editor-button${open ? ' is-open' : ''}`}
        aria-expanded={open}
        aria-controls={open ? regionId : undefined}
        aria-label={buttonAriaLabel}
        title={title}
        onClick={onToggle}
      >
        {!ready && loaded && <span className="model-warning-dot" aria-label="模型配置不可用" />}
        <span className="model-name truncate" title={nameTitle}>{displayLabel}</span>
        {showEffort && (
          <span className="model-effort">· {effort ? effortLabel(effort) : '默认'}</span>
        )}
        <CaretIcon />
      </button>
    </div>
  )
}

export function ChatModelBody({
  settings,
  activeBinding,
  onOpenSettings,
  onCloseAfterSelect,
}: {
  settings: ChatSettingsState
  activeBinding?: ActiveTaskBindingInfo
  onOpenSettings: () => void
  onCloseAfterSelect?: () => void
}) {
  const { value, catalog, busy } = settings
  const sessionDoc = value?.documents.session.settings
  const canInherit = !!sessionDoc && (sessionDoc.model !== null || sessionDoc.generation !== null)

  const saveModelPatch = async (patch: Partial<ChatSettings>) => {
    if (!value) return
    const ok = await settings.save({ ...value.documents.session.settings, ...patch })
    if (ok !== false) onCloseAfterSelect?.()
  }

  return (
    <ModelSelectionPanel
      catalog={catalog}
      model={settings.model}
      efforts={settings.efforts}
      effort={settings.effort}
      busy={busy || !value}
      loading={value === null && !settings.error}
      loadError={value === null ? settings.error : ''}
      onRetryLoad={() => void settings.reload()}
      saveError={value !== null ? settings.error : ''}
      listAriaLabel="会话模型"
      sourceLabel={modelSourceDisplay(value?.sources?.model?.scope)}
      canInherit={canInherit}
      activeBinding={
        activeBinding ??
        (settings.active
          ? {
              isRunningOrInterrupted: true,
              isInterrupted: false,
              known: false,
              model: null,
              effort: '',
              permissionPreset: null,
              fallbackText: '继续使用原任务设置',
            }
          : undefined)
      }
      presets={settings.permissionPresets}
      effortLabel={effortLabel}
      onSelectModel={nextModel => {
        if (!value) return
        if (
          settings.model?.provider_id === nextModel.provider_id &&
          settings.model?.model_id === nextModel.model_id
        ) {
          onCloseAfterSelect?.()
          return
        }
        return saveModelPatch({ model: nextModel, generation: {} })
      }}
      onSelectEffort={nextEffort => saveModelPatch({ generation: { reasoning_effort: nextEffort } })}
      onInherit={() => saveModelPatch({ model: null, generation: null })}
      onOpenSettings={onOpenSettings}
    />
  )
}

/** Standalone wrapper preserving `ChatModelControl` for isolated tests & embeds. */
export function ChatModelControl({
  settings,
  onOpenSettings,
  activeBinding,
  selection: externalSelection,
}: {
  settings: ChatSettingsState
  onOpenSettings: () => void
  activeBinding?: ActiveTaskBindingInfo
  selection?: ComposerSelectionController
}) {
  const localSelection = useComposerSelection()
  const selection = externalSelection ?? localSelection
  const isOpen = selection.activePanel === 'model'

  return (
    <div className="composer-model-wrap">
      <ChatModelTrigger
        triggerRef={selection.modelTriggerRef}
        model={settings.model}
        catalog={settings.catalog}
        effort={settings.effort}
        efforts={settings.efforts}
        ready={settings.ready}
        loaded={!!settings.value}
        open={isOpen}
        regionId={selection.regionId}
        onToggle={() => selection.toggle('model')}
      />
      {!externalSelection && isOpen && (
        <ComposerSelectionShell
          selection={selection}
          title="模型与思考程度"
          subtitle="当前会话"
          align="right"
        >
          <ChatModelBody
            settings={settings}
            activeBinding={activeBinding}
            onOpenSettings={onOpenSettings}
            onCloseAfterSelect={() => selection.close({ restoreFocus: 'trigger' })}
          />
        </ComposerSelectionShell>
      )}
    </div>
  )
}
