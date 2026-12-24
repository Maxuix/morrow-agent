import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { ApiError, formatApiError, type ApiClient } from '../../api/client'
import { taskWorkflowAvailable, type ChatCapabilities, type InteractionInput } from '../../api/chat'
import type { ChatSettings } from '../../api/settings'
import { isCredentialConfigured, type PlanWorkflowRequestWire, type SessionWire } from '../../api/types'
import { attachmentsCompatible, useAttachments } from '../../state/attachments'
import { admitChat, chatReceiptAccepted, type DraftStorage, OutboxStorage } from '../../state/chat'
import { draftPlanKey } from '../../state/localDraft'
import { createBrowserSafeStorage } from '../../state/storage'
import { AttachmentComposer } from '../AttachmentComposer'
import { ChatComposer, ComposerSelectionHost } from '../ChatComposer'
import {
  ChatModelTrigger,
  ChatPermissionTrigger,
  ChatSettingsLoadError,
  effortLabel,
  useChatSettings,
} from '../ChatSettingsBar'
import { modelSourceDisplay, permissionShortLabel } from '../lib/composerSelection'
import { commandId } from '../lib/editor'
import type { AppLocation, DirtyGuard } from '../../state/navigation'
import { LeaveGuardDialog, useLeaveGuard, useLeavePrompt } from '../management/LeaveGuard'
import { ShellSidebarToggle } from '../pages/PageScaffold'
import { applyAssetCommand } from '../knowledgeCommands'
import { composerCommands } from '../lib/composerCommands'
import { workflowTarget } from '../lib/taskPlan'
import { PermissionOptionGroup, ModelSelectionPanel } from './ComposerSelectionArea'
import { useComposerSelection } from './useComposerSelection'
import { UncertainMessageBar, WorkflowPickerPanel, WorkflowPlusMenuItem, WorkflowReferenceTag } from './WorkflowReferenceTag'

const FIRST_TURN_DEFAULTS: ChatSettings = {model: null, generation: null, permission: null}

export function DraftSession({client, workspace, workspaceName, draftId, capabilities, drafts, storage, registerGuard, onPersistSession, onSelectSession, onSessionUpserted, onSettings, onNavigate}: {
  client: ApiClient; workspace: string; workspaceName?: string; draftId: string; capabilities: ChatCapabilities; drafts: DraftStorage; storage?: Storage
  registerGuard?: (guard: DirtyGuard) => () => void
  onPersistSession: (workspace: string, key?: string) => Promise<SessionWire>
  onSelectSession: (sessionId: string, draftId?: string | null) => void
  onSessionUpserted: (session: SessionWire) => void
  onNavigate?: (location: AppLocation, returnTo?: AppLocation) => void
  onSettings?: () => void
}) {
  const [safeStorage] = useState<Storage>(() => storage ?? createBrowserSafeStorage('session'))
  const sessionKey = `morrow.draft-session.${workspace}.${draftId}`
  const [createdId, setCreatedId] = useState(() => safeStorage.getItem(sessionKey))
  const [initialDraft] = useState(() => drafts.readDraft(workspace, createdId ?? draftId))
  const [text, setText] = useState(initialDraft.text)
  const [workflow, setWorkflow] = useState(initialDraft.workflow ?? null)
  const workflowChatRouting = capabilities.features.workflow_chat_routing?.available === true
  const textRef = useRef(text)
  const unsavedSend = useRef<string | null>(null)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [draftError, setErrorMessage] = useState<string | null>(null)
  const unsaved = useRef(false)
  const setDraftError = (message: string | null) => {
    unsaved.current = !!message
    setErrorMessage(message)
  }
  const { open: guardOpen, confirmLeave, settle } = useLeavePrompt()
  useLeaveGuard(registerGuard, Boolean(draftError), () => (unsaved.current ? confirmLeave() : Promise.resolve(true)))
  const [outbox] = useState(() => new OutboxStorage(safeStorage))
  const createdRef = useRef<SessionWire | null>(null)
  const [uncertain, setUncertain] = useState(() => createdId ? outbox.read(workspace, createdId) : null)
  const [pendingPlan, setPendingPlan] = useState<{request: PlanWorkflowRequestWire; text: string} | null>(() => {
    try { return createdId ? JSON.parse(safeStorage.getItem(draftPlanKey(workspace, createdId)) ?? 'null') : null } catch { return null }
  })
  const alive = useRef(true)
  useLayoutEffect(() => { alive.current = true; return () => { alive.current = false } }, [])
  const binding = useChatSettings({client, workspace, session: null, active: false, onPermission: () => {}})
  const [overrides, setOverrides] = useState<ChatSettings>(initialDraft.settings ?? FIRST_TURN_DEFAULTS)
  const model = overrides.model ?? binding.model
  const provider = binding.catalog?.providers.find(p => p.provider_id === model?.provider_id)
  const permission = overrides.permission ?? binding.permission
  const selectedPermission = binding.permissionPresets.find(p => p.preset === permission)
  const selectedModel = provider?.models.find(m => m.model_id === model?.model_id)
  const availableModel = isCredentialConfigured(provider?.credential_status) && !!selectedModel
  const efforts = selectedModel?.effective_capabilities?.reasoning_efforts ?? []
  const effort = overrides.generation === null ? binding.effort : (overrides.generation.reasoning_effort ?? '')
  const ready = availableModel && !!selectedPermission?.available
    && (!effort || efforts.includes(effort))
  const fileInput = useRef<HTMLInputElement>(null)
  const attachments = useAttachments(client, workspace, createdId ?? draftId, capabilities.attachment_limits, safeStorage)
  const [files, setFiles] = useState<File[]>([])
  const [refPaths, setRefPaths] = useState<string[]>([])
  useEffect(() => {
    if (createdId && files.length) { attachments.add(files); setFiles([]) }
  }, [createdId, files, attachments.add])
  useEffect(() => {
    if (createdId && refPaths.length) {
      refPaths.forEach(path => void attachments.reference(path))
      setRefPaths([])
    }
  }, [createdId, refPaths, attachments.reference])

  const selection = useComposerSelection()
  const { isSheet } = selection

  const ensureSession = async (saveCurrent = true) => {
    if (saveCurrent) drafts.write(workspace, createdRef.current?.session_id ?? createdId ?? draftId, textRef.current)
    const session = createdRef.current ?? await onPersistSession(workspace, `cmd_chat_session_${draftId}`)
    sessionStorageSet(safeStorage, sessionKey, session.session_id)
    drafts.move(workspace, draftId, session.session_id)
    createdRef.current = session
    if (alive.current) setCreatedId(session.session_id)
    return session
  }

  const saveDraft = (value: string, settings: ChatSettings, selected = workflow) => {
    try {
      drafts.write(workspace, createdRef.current?.session_id ?? createdId ?? draftId, value,
        settings.model || settings.permission || settings.generation ? settings : null, selected)
      setDraftError(null)
    } catch (cause) {
      setDraftError(cause instanceof Error ? cause.message : '草稿保存失败，请复制当前输入。')
    }
  }
  const onText = (value: string) => {
    unsavedSend.current = null
    setText(value)
    textRef.current = value
    saveDraft(value, overrides)
  }
  const choose = (settings: ChatSettings) => {
    setOverrides(settings)
    saveDraft(textRef.current, settings)
  }
  useEffect(() => {
    const cleared = (event: Event) => {
      if ((event as CustomEvent<string>).detail === drafts.key(workspace, createdId ?? draftId)) {
        setText(''); textRef.current = ''; setOverrides(FIRST_TURN_DEFAULTS); setWorkflow(null); setDraftError(null)
      }
      else if (draftError) onText(textRef.current)
    }
    const guard = (event: Event) => { if (unsaved.current) event.preventDefault() }
    window.addEventListener('morrow:draft-cleared', cleared)
    window.addEventListener('morrow:before-workspace-switch', guard)
    return () => {
      window.removeEventListener('morrow:draft-cleared', cleared)
      window.removeEventListener('morrow:before-workspace-switch', guard)
    }
  }, [drafts, workspace, draftId, createdId, draftError, overrides, workflow])

  const openSession = (session: SessionWire, submittedText: string, references?: InteractionInput['attachments'], draftId?: string | null) => {
    const saved = drafts.readDraft(workspace, session.session_id)
    if (!saved.text && !saved.settings && !saved.workflow) {
      enterSession(session, references, draftId)
      return
    }
    if (saved.text === submittedText) {
      drafts.remove(drafts.key(workspace, session.session_id))
    } else {
      drafts.write(workspace, session.session_id, drafts.read(workspace, session.session_id), null, null)
    }
    enterSession(session, references, draftId)
  }

  const enterSession = (session: SessionWire, references?: InteractionInput['attachments'], draftId?: string | null) => {
    safeStorage.removeItem(sessionKey)
    attachments.consume(references)
    onSessionUpserted(session)
    if (alive.current) {
      if (draftId === undefined) onSelectSession(session.session_id)
      else onSelectSession(session.session_id, draftId)
    }
  }

  const saveSessionSettings = async (sessionId: string) => {
    if (!(overrides.model || overrides.permission || overrides.generation)) return
    const settings = await client.chatSettings(workspace, sessionId)
    const document = settings.documents.session
    const currentModel = document.settings.model
    if (currentModel?.provider_id !== overrides.model?.provider_id ||
        currentModel?.model_id !== overrides.model?.model_id || document.settings.permission !== overrides.permission ||
        (document.settings.generation !== null) !== (overrides.generation !== null) ||
        (document.settings.generation?.reasoning_effort ?? null) !== (overrides.generation?.reasoning_effort ?? null)) {
      await client.saveChatSettings(workspace, sessionId, 'session', overrides, document.revision)
    }
  }

  const imageSupported = !!selectedModel?.effective_capabilities?.input_types.includes('image')
  const compatible = attachmentsCompatible(attachments.entries, imageSupported)
  const composerReady = ready && !uncertain && !pendingPlan && attachments.ready && compatible

  // React may batch two clicks before the pending state disables the button.
  const submitting = useRef(false)
  const submit = async (retry: InteractionInput | null = null, discard = false) => {
    if (submitting.current || pending || pendingPlan || (!retry && (!composerReady || (!textRef.current.trim() && !attachments.references.length)))) return
    setPending(true)
    setError(null)
    const input: InteractionInput = retry ?? {
      client_message_id: commandId('chat'),
      text: textRef.current,
      intent: 'send',
      settings: overrides,
      ...(workflow && workflowChatRouting ? {workflow_reference: workflow.reference} : {}),
      attachments: attachments.references,
    }
    submitting.current = true
    try {
      if (!retry) {
        if (draftError) unsavedSend.current = input.client_message_id
        else drafts.markSent(workspace, createdId ?? draftId, input.client_message_id)
      }
      const session = await ensureSession(false)
      outbox.write(workspace, session.session_id, input)
      if (alive.current) setUncertain(input)
      const result = discard ? {receipt: await client.chatDiscard(workspace, session.session_id, input.client_message_id), rejection: undefined}
        : await admitChat(client, workspace, session.session_id, input, retry !== null)
      if (outbox.read(workspace, session.session_id)?.client_message_id !== input.client_message_id) return
      const accepted = chatReceiptAccepted(result.receipt, input)
      if (!accepted && !result.rejection && !(discard && result.receipt === null)) {
        if (alive.current) setError('回执不匹配，请核对原消息。')
        return
      }
      outbox.write(workspace, session.session_id, null)
      if (alive.current) setUncertain(null)
      if (accepted) {
        const unchanged = drafts.matchesSent(workspace, session.session_id, input)
        const sameUnsaved = unsavedSend.current === input.client_message_id
        if (alive.current && unsaved.current && !sameUnsaved) {
          // The user typed a new, unsaved draft while the send was in flight.
          // Keep this composer and its session association until it can be saved.
          attachments.consume(input.attachments)
          onSessionUpserted(session)
        } else {
          if (alive.current) {
            // App checks the guard synchronously before React commits the reset.
            setDraftError(null)
            if ((unchanged || sameUnsaved) && textRef.current === input.text) { textRef.current = ''; setText('') }
            setOverrides(FIRST_TURN_DEFAULTS)
            setWorkflow(null)
          }
          if (unchanged) openSession(session, input.text, input.attachments)
          else {
            drafts.finishMove(workspace, session.session_id)
            enterSession(session, input.attachments)
          }
        }
      } else if (alive.current) {
        setError(result.rejection ?? '未收到原消息的接纳回执，草稿已保留。')
      }
    } catch (cause) {
      if (alive.current) setError(formatApiError(cause, '发送失败，请重试。'))
    } finally {
      submitting.current = false
      if (alive.current) setPending(false)
    }
  }

  const runAttachSetup = async (fn: () => void) => {
    if (pending || uncertain || pendingPlan) return
    if (draftError) { setError('请先清理草稿空间再添加附件。'); return }
    setPending(true)
    setError(null)
    try {
      await ensureSession()
      if (alive.current) fn()
    } catch (cause) { if (alive.current) setError(formatApiError(cause, '无法创建附件会话，请重试。')) }
    finally { if (alive.current) setPending(false) }
  }

  const attach = (selected: File[]) => selected.length ? runAttachSetup(() => setFiles(selected)) : Promise.resolve()

  const referenceWorkspaceFile = async (path: string) => {
    if (pending || uncertain || pendingPlan) return
    if (createdId) { await attachments.reference(path); return }
    await runAttachSetup(() => setRefPaths(current => [...current, path]))
  }

  const plan = async (fullText: string, discard = false) => {
    const original = pendingPlan
    const objective = original?.request.task.objective ?? workflowTarget(fullText)
    if (!objective) { setError('请在 /workflow 后填写任务目标。'); return }
    if (!original && draftError) { setError('请先清理草稿空间再生成工作流计划。'); return }
    if (pending || uncertain || (!original && (!ready || !attachments.ready))) return
    setPending(true)
    setError(null)
    try {
      const session = await ensureSession()
      const planKey = draftPlanKey(workspace, session.session_id)
      if (!original) await saveSessionSettings(session.session_id)
      const key = commandId('plan')
      const accepted = original ?? {text: fullText, request: {
        command_id: key, session_id: session.session_id, origin_interaction_id: `planning_${key}`,
        task: {objective, scope: [], constraints: [], source_refs: []}, operation: 'generate' as const,
        ...(attachments.references.length ? {attachments: attachments.references} : {}),
      }}
      safeStorage.setItem(planKey, JSON.stringify({...accepted, draftId}))
      if (alive.current) setPendingPlan(accepted)
      let operation
      let rejection: string | undefined
      if (discard) {
        operation = await client.taskPlanDiscard(workspace, session.session_id, accepted.request.command_id)
      } else if (original) {
        try { operation = await client.taskPlanCommand(workspace, session.session_id, original.request.command_id) }
        catch (cause) { if (!(cause instanceof ApiError) || cause.status !== 404) throw cause }
      }
      if (!operation && !discard) {
        try { operation = await client.taskPlanGenerate(workspace, session.session_id, accepted.request) }
        catch (cause) {
          if (!(cause instanceof ApiError) || !cause.admissionRejected) throw cause
          operation = await client.taskPlanDiscard(workspace, session.session_id, accepted.request.command_id)
          rejection = cause.message
        }
      }
      safeStorage.removeItem(planKey)
      if (alive.current) setPendingPlan(null)
      if (operation) openSession(session, accepted.text, accepted.request.attachments as InteractionInput['attachments'], operation.result_draft_id ?? null)
      else if (alive.current) setError(rejection ?? '原计划未接纳且不会再生成。可以提交新目标。')
    } catch (cause) {
      if (alive.current) setError(formatApiError(cause, '无法生成计划。'))
    }
    finally { if (alive.current) setPending(false) }
  }

  const trimmed = text.trimStart()
  const isPlanDraft = /^\/(workflow|plan)(?:\s|$)/.test(trimmed)
  const composerLocked = pending || !!uncertain || !!pendingPlan
  const canAttach = !draftError && !uncertain && !pendingPlan
  const commands = composerCommands({
    draft: true, planning: taskWorkflowAvailable(capabilities), routing: workflowChatRouting,
    locked: composerLocked, setupRequired: !ready,
  })
  const command = (name: string, fullText?: string) => {
    if (name === '/workflow' || name === '/plan') {
      void plan(fullText ?? name)
      return
    }
    if (text.startsWith('/')) onText('')
    if (name === '/grant') selection.open('permission')
    else if (name === '/use-workflow') selection.open('workflow', { workflowTrigger: 'plus' })
    else applyAssetCommand(fullText ?? name, {
      navigate: (location, back) => onNavigate?.(location, back),
      openLearningReview: () => setError('发送首条消息后可审阅本轮学习。'),
      notify: setError,
    })
  }
  const providers = binding.catalog?.providers ?? []
  const hasUsableModel = providers.some(p => isCredentialConfigured(p.credential_status) && p.models.length > 0)
  const staleModelRef = Boolean(model && (!provider || !selectedModel))
  const showAttachments = Boolean(createdId || attachments.entries.length > 0 || /(?:^|\s)@([^\s]*)$/.test(text))
  const draftAttachments = createdId ? attachments : { ...attachments, reference: referenceWorkspaceFile }

  const projectLabel = workspaceName || workspace
  const examplePrompt = `请帮我梳理项目「${projectLabel}」的目录结构、核心入口与近期改动。`
  const effortUnsupported = Boolean(availableModel && effort && !efforts.includes(effort))
  const modelUnavailableReason = model && provider && !isCredentialConfigured(provider.credential_status)
    ? `模型服务「${provider.provider_id}」尚未配置凭据`
    : staleModelRef && model
      ? providers.length === 0
        ? `原默认模型「${model.provider_id} / ${model.model_id}」不可用（尚未连接模型服务）`
        : `原模型「${model.provider_id} / ${model.model_id}」不可用，请重新选择可用模型`
      : effortUnsupported
        ? `思考参数（${effort}）不受所选模型支持，请重新选择`
        : !binding.catalog || !hasUsableModel
          ? '还没有可用模型'
          : '默认模型未就绪'

  return (
    <section
      ref={selection.workspaceRef}
      className="chat-session-workspace draft-session-workspace"
      aria-label="中心 Chat"
      data-draft-id={draftId}
    >
      <header ref={selection.headerRef} className="chat-session-header">
        <div className="chat-session-header-start">
          <ShellSidebarToggle />
          <div className="chat-session-title">
            <h2 title={workspaceName ? `${workspaceName} · 新对话` : '新对话'}>
              {workspaceName ? `${workspaceName} · 新对话` : '新对话'}
            </h2>
          </div>
        </div>
      </header>
      <div
        ref={selection.transcriptRef}
        className="chat-transcript"
        aria-label="对话历史"
        hidden={isSheet}
        inert={isSheet}
      >
        <div className="chat-reading">
          <div className="chat-empty">
            <h3>今天想完成什么？</h3>
            {binding.value && !binding.error && !availableModel && (
              <p className="chat-empty-note">
                {hasUsableModel ? '可先写下任务，选择可用模型后再发送。' : '可先写下任务，连接模型后再发送。'}
              </p>
            )}
            {ready && !text && attachments.entries.length === 0 && (
              <div className="chat-example-list">
                <button
                  type="button"
                  className="editor-button chat-example-prompt"
                  onClick={() => {
                    onText(examplePrompt)
                    const el = selection.textareaRef.current
                    if (el) {
                      el.focus()
                      el.setSelectionRange(examplePrompt.length, examplePrompt.length)
                    }
                  }}
                >
                  示例：{examplePrompt}
                </button>
              </div>
            )}
          </div>
        </div>
      </div>

      <ComposerSelectionHost
        selection={selection}
        text={text}
        commands={commands}
        canAttach={canAttach}
        hasAttachments={attachments.entries.length > 0}
        pending={pending}
        ready={composerReady}
        plusItems={workflowChatRouting && (
          <WorkflowPlusMenuItem disabled={composerLocked} onClick={() => selection.open('workflow', { workflowTrigger: 'plus' })} />
        )}
        onPickFiles={() => fileInput.current?.click()}
        onText={onText}
        onCommand={command}
        onSend={() => void submit()}
        permissionPanel={{
          title: '权限 · 本条消息',
          subtitle: isPlanDraft
            ? '当前为 /workflow 计划路径：选择将保存为新会话设置'
            : '普通发送作用于本条消息；/workflow 生成计划将写入新会话设置',
          content: (
            <>
              <PermissionOptionGroup
                ariaLabel="首轮权限"
                presets={binding.permissionPresets}
                selected={permission}
                loading={binding.value === null && !binding.error}
                loadError={binding.value === null ? binding.error : ''}
                onRetryLoad={() => void binding.reload()}
                busy={composerLocked}
                saveError={binding.value !== null ? binding.error : ''}
                onSelect={nextPermission => {
                  choose({ ...overrides, permission: nextPermission })
                  selection.close({ restoreFocus: 'trigger' })
                }}
              />
              {overrides.permission !== null && binding.permission && (
                <div className="selection-panel-footer">
                  <button
                    type="button"
                    className="editor-button"
                    disabled={composerLocked}
                    onClick={() => {
                      choose({ ...overrides, permission: null })
                      selection.close({ restoreFocus: 'trigger' })
                    }}
                  >
                    恢复继承（{permissionShortLabel(binding.permission, binding.permissionPresets)}）
                  </button>
                </div>
              )}
            </>
          ),
        }}
        modelPanel={{
          title: '模型与思考程度',
          subtitle: isPlanDraft ? '新会话（生成计划）' : '本条消息',
          content: (
            <ModelSelectionPanel
              catalog={binding.catalog}
              model={model}
              efforts={efforts}
              effort={effort}
              busy={composerLocked}
              loading={binding.value === null && !binding.error}
              loadError={binding.value === null ? binding.error : ''}
              onRetryLoad={() => void binding.reload()}
              saveError={binding.value !== null ? binding.error : ''}
              listAriaLabel="首轮模型"
              sourceLabel={modelSourceDisplay(
                binding.value?.sources?.model?.scope,
                !!(overrides.model || overrides.generation),
                isPlanDraft,
              )}
              canInherit={!!(overrides.model || overrides.generation)}
              effortLabel={effortLabel}
              onSelectModel={nextModel => {
                choose({ ...overrides, model: nextModel, generation: {} })
                selection.close({ restoreFocus: 'trigger' })
              }}
              onSelectEffort={nextEffort => {
                choose({ ...overrides, generation: { reasoning_effort: nextEffort } })
                selection.close({ restoreFocus: 'trigger' })
              }}
              onInherit={() => {
                choose({ ...overrides, model: null, generation: null })
                selection.close({ restoreFocus: 'trigger' })
              }}
              onOpenSettings={onSettings}
            />
          ),
        }}
        workflowPanel={workflowChatRouting && (
          <WorkflowPickerPanel
            client={client}
            value={workflow}
            disabled={composerLocked}
            selection={selection}
            onChange={value => {
              setWorkflow(value)
              saveDraft(textRef.current, overrides, value)
            }}
          />
        )}
      />

      <div ref={selection.bottomRef} className="chat-bottom" hidden={isSheet} inert={isSheet}>
        <div className="chat-reading">
          {error && <p role="alert" className="text-sm text-failed">{error}</p>}
          {draftError && <p role="alert" className="text-sm text-failed">{draftError}</p>}
          <ChatSettingsLoadError settings={binding}/>
          {!ready && binding.value && !binding.error && (overrides.permission && !selectedPermission?.available
            ? <p role="status">所选权限模式已不可用，请重新选择首轮权限。</p>
            : binding.catalog && overrides.model && !availableModel
              ? (
                <div className="composer-status-row" role="status">
                  <span>所选模型「{overrides.model.provider_id} / {overrides.model.model_id}」不可用</span>
                  {hasUsableModel && (
                    <button type="button" className="editor-button settings-warning" onClick={() => selection.open('model')}>
                      选择可用模型
                    </button>
                  )}
                  {onSettings && (
                    <button type="button" className="editor-button" onClick={onSettings}>
                      {hasUsableModel ? '模型设置' : '连接模型'}
                    </button>
                  )}
                </div>
              )
              : (
                <div className="composer-status-row" role="status">
                  <span>{modelUnavailableReason}</span>
                  {(hasUsableModel && staleModelRef) || effortUnsupported ? (
                    <>
                      <button type="button" className="editor-button settings-warning" onClick={() => selection.open('model')}>
                        选择可用模型
                      </button>
                      <button type="button" className="editor-button" onClick={onSettings}>
                        模型设置
                      </button>
                    </>
                  ) : (
                    <button type="button" className="editor-button settings-warning" onClick={onSettings}>
                      连接模型
                    </button>
                  )}
                </div>
              ))}
          {uncertain && <UncertainMessageBar label={`待核对：${uncertain.text ?? '附件消息'}`} pending={pending} onRetry={() => void submit(uncertain)} onDiscard={() => void submit(uncertain, true)} />}
          {pendingPlan && <div className="chat-queued"><span>待核对的计划：{pendingPlan.request.task.objective}</span><button type="button" className="editor-button" disabled={pending} onClick={() => void plan(pendingPlan.text)}>核对并打开原计划</button><button type="button" className="editor-button" disabled={pending} onClick={() => void plan(pendingPlan.text, true)}>核对并放弃未接纳计划</button></div>}
          <input ref={fileInput} type="file" multiple hidden onChange={e => {void attach(Array.from(e.target.files ?? [])); e.target.value = ''}} />
          <ChatComposer
            selection={selection}
            text={text}
            onText={onText}
            onSend={() => void submit()}
            active={false}
            running={false}
            pending={pending}
            ready={composerReady}
            capabilities={capabilities}
            commands={commands}
            canAttach={canAttach}
            onPickFiles={() => fileInput.current?.click()}
            onFiles={selected => void attach(Array.from(selected))}
            hasAttachments={attachments.entries.length > 0}
            tags={workflowChatRouting && (
              <WorkflowReferenceTag
                value={workflow}
                open={selection.activePanel === 'workflow'}
                disabled={composerLocked}
                regionId={selection.regionId}
                chipRef={selection.workflowChipRef}
                onToggle={() => selection.toggle('workflow')}
                onClear={() => {
                  setWorkflow(null)
                  saveDraft(textRef.current, overrides, null)
                }}
              />
            )}
            accessories={showAttachments && (
              <AttachmentComposer
                client={client}
                workspace={workspace}
                session={createdId ?? draftId}
                text={text}
                onText={onText}
                attachments={draftAttachments}
                imageSupported={imageSupported}
                disabled={pending || !!uncertain}
              />
            )}
            permissionControl={
              <ChatPermissionTrigger
                triggerRef={selection.permissionTriggerRef}
                permission={permission}
                presets={binding.permissionPresets}
                open={selection.activePanel === 'permission'}
                regionId={selection.regionId}
                scopePrefix="首轮权限"
                unavailable={!!overrides.permission && !selectedPermission?.available}
                title="首轮权限预设"
                onToggle={() => selection.toggle('permission')}
              />
            }
            modelControl={
              <ChatModelTrigger
                triggerRef={selection.modelTriggerRef}
                model={model}
                catalog={binding.catalog}
                effort={effort}
                efforts={efforts}
                ready={availableModel && (!effort || efforts.includes(effort))}
                loaded={!!binding.value}
                open={selection.activePanel === 'model'}
                regionId={selection.regionId}
                ariaLabelPrefix="首轮模型"
                title="首轮模型与思考程度"
                onToggle={() => selection.toggle('model')}
              />
            }
            onCommand={command}
            onStop={() => {}}
          />
        </div>
      </div>
      <LeaveGuardDialog
        open={guardOpen}
        title="草稿尚未保存到本地存储"
        description="由于浏览器存储空间不足，当前输入尚未持久化；离开将丢失这些修改。"
        onDiscard={() => {
          setDraftError(null)
          settle(true)
        }}
        onStay={() => settle(false)}
      />
    </section>
  )
}

function sessionStorageSet(storage: Storage, key: string, value: string) {
  storage.setItem(key, value)
}
