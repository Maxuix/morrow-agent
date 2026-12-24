import { type RefObject, useEffect, useRef, useState, type ReactNode } from 'react'
import type { ChatCapabilities } from '../api/chat'
import { ComposerSelectionShell } from './chat/ComposerSelectionArea'
import { type ComposerSelectionController, useComposerSelection } from './chat/useComposerSelection'

export function shouldSend(event: {key: string; shiftKey: boolean; isComposing: boolean; keyCode?: number}, composing: boolean) {
  return event.key === 'Enter' && !event.shiftKey && !event.isComposing && !composing && event.keyCode !== 229
}
export interface ChatCommand {
  name: string
  label: string
  aliases?: string[]
  aliasOf?: string
  disabled?: boolean
  disabledReason?: string
  shortcut?: boolean
  acceptsArguments?: boolean
  requiresArguments?: boolean
}

/**
 * Command dispatch: the command must be the first token of the message.
 * `/workflow <目标>` dispatches with the full text; quoted text, code blocks
 * and paths never start the message, so they are sent as ordinary chat.
 */
export function resolveCommand(text: string, commands: ChatCommand[]): {command: ChatCommand; fullText: string} | null {
  if (!text.startsWith('/')) return null
  const trimmed = text.trim()
  const exact = commands.find(c => c.name === trimmed)
  if (exact?.disabled) return null
  if (exact && !exact.requiresArguments) return {command: exact, fullText: trimmed}
  const first = trimmed.split(/\s+/, 1)[0]
  const prefixed = commands.find(c => c.name === first && c.acceptsArguments)
  if (prefixed && !prefixed.disabled && trimmed.length > prefixed.name.length) return {command: prefixed, fullText: trimmed}
  return null
}

/**
 * The completion menu opens manually or whenever the text starts with '/',
 * and a click outside the menu keeps it closed until the text changes again,
 * so it never lingers under other popovers.
 */
export function commandMenuVisible(manualOpen: boolean, dismissed: boolean, text: string): boolean {
  return !dismissed && (manualOpen || looksLikeSlashCommand(text))
}

export function looksLikeSlashCommand(text: string): boolean {
  return /^\/(?:[a-z][a-z-]*)?(?:\s|$)/i.test(text)
}

/**
 * “引用工作区文件” inserts the @ trigger the attachment search listens for.
 * A trailing @-token already counts as referencing; otherwise a word
 * boundary is added so the search regex `(?:^|\s)@…$` actually matches.
 */
export function insertFileReference(text: string): string {
  if (/(?:^|\s)@[^\s]*$/.test(text)) return text
  return text && !/\s$/.test(text) ? `${text} @` : `${text}@`
}

/** The character budget surfaces only near the limit, never as a permanent counter. */
export function charHintRemaining(limit: number, length: number): number | null {
  if (!(limit > 0)) return null
  const remaining = limit - length
  return remaining <= Math.max(200, Math.floor(limit * 0.1)) ? Math.max(remaining, 0) : null
}

const PlusIcon = () => <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M8 3v10M3 8h10" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round"/></svg>
const SendIcon = () => <svg width="15" height="15" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M8 13V3M3.5 7.5 8 3l4.5 4.5" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"/></svg>
const StopIcon = () => <svg width="11" height="11" viewBox="0 0 12 12" aria-hidden="true"><rect x="2.5" y="2.5" width="7" height="7" rx="1.5" fill="currentColor"/></svg>
const PauseIcon = () => <svg width="11" height="11" viewBox="0 0 12 12" aria-hidden="true"><rect x="3" y="2.5" width="2.4" height="7" rx="1" fill="currentColor"/><rect x="6.6" y="2.5" width="2.4" height="7" rx="1" fill="currentColor"/></svg>
const ResumeIcon = () => <svg width="11" height="11" viewBox="0 0 12 12" aria-hidden="true"><path d="M3.5 2.5v7M3.5 6l5-3.5v7z" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round" fill="none"/></svg>

/** Derived primary run control handed to the composer (P09.1, D01). */
export interface ComposerPrimaryControl {
  kind: 'pause' | 'resume'
  label: string
  /** Intent accepted but not settled; the button waits, disabled. */
  settling: boolean
  /** Non-null disables the control and explains why (e.g. pending wiring). */
  disabledReason: string | null
  onTrigger: () => void
}

export function ComposerPlusPanel({
  selection,
  canAttach,
  pending,
  text,
  workflow,
  plusItems,
  shortcuts,
  onPickFiles,
  onText,
  onPrepareWorkflow,
  focusInput,
}: {
  selection: ComposerSelectionController
  canAttach: boolean
  pending: boolean
  text: string
  workflow?: ChatCommand
  shortcuts?: ReactNode
  plusItems?: ReactNode
  onPickFiles?: () => void
  onText: (text: string) => void
  onPrepareWorkflow: (command: ChatCommand) => void
  focusInput: () => void
}) {
  return (
    <ComposerSelectionShell
      selection={selection}
      title="输入工具"
      role="menu"
      align="left"
    >
      <div className="selection-group">
        <span className="selection-section-label">附件与上下文</span>
        {canAttach && onPickFiles && (
          <button
            type="button"
            role="menuitem"
            className="selection-option"
            disabled={pending}
            onClick={() => {
              selection.close({ restoreFocus: false })
              onPickFiles()
            }}
          >
            <span className="selection-option-head">
              <span className="selection-option-title">上传附件</span>
              <span className="menu-note">拖拽 / 粘贴</span>
            </span>
          </button>
        )}
        {canAttach && (
          <button
            type="button"
            role="menuitem"
            className="selection-option"
            disabled={pending}
            onClick={() => {
              onText(insertFileReference(text))
              selection.close({ restoreFocus: 'textarea-end' })
              focusInput()
            }}
          >
            <span className="selection-option-head">
              <span className="selection-option-title">引用工作区文件</span>
              <span className="menu-note">@ · 按 ↓ 键盘选取</span>
            </span>
          </button>
        )}
      </div>

      <div className="selection-group border-t border-subtle pt-2">
        <span className="selection-section-label">任务与命令</span>
        {workflow && (
          <button
            type="button"
            role="menuitem"
            className="selection-option"
            disabled={pending || workflow.disabled}
            onClick={() => onPrepareWorkflow(workflow)}
          >
            <span className="selection-option-head">
              <span className="selection-option-title">生成工作流计划</span>
              <span className="menu-note">/workflow</span>
            </span>
          </button>
        )}
        {plusItems}
        <button
          type="button"
          role="menuitem"
          className="selection-option"
          onClick={() => selection.open('command', { commandTrigger: 'plus' })}
        >
          <span className="selection-option-head">
            <span className="selection-option-title">查看命令</span>
            <span className="menu-note">/</span>
          </span>
        </button>
      </div>

      {shortcuts && (
        <div className="selection-group border-t border-subtle pt-2">
          <span className="selection-section-label">项目工具与管理入口</span>
          {shortcuts}
        </div>
      )}
    </ComposerSelectionShell>
  )
}

function CommandShortcuts({ commands, selection, onCommand }: {
  commands: ChatCommand[]
  selection: ComposerSelectionController
  onCommand: (name: string) => void
}) {
  return commands.filter(command => command.shortcut).map(command => (
    <button key={command.name} type="button" role="menuitem" className="selection-option"
      disabled={command.disabled} onClick={() => {
        selection.close({restoreFocus: false, dismissCommand: true})
        onCommand(command.name)
      }}>
      <span className="selection-option-head">
        <span className="selection-option-title">{command.label}</span>
        <span className="menu-note">{command.disabledReason ?? command.name}</span>
      </span>
    </button>
  ))
}

export function ComposerCommandPanel({
  selection,
  text,
  commands,
  sendDisabled,
  activeIntent,
  onCommand,
  onPrepareCommand,
  onSendOrdinary,
  focusInput,
}: {
  selection: ComposerSelectionController
  text: string
  commands: ChatCommand[]
  sendDisabled: boolean
  activeIntent: 'send' | 'steer' | 'follow_up'
  onCommand: (command: string, fullText?: string) => void
  onPrepareCommand: (command: ChatCommand) => void
  onSendOrdinary: (intent: 'send' | 'steer' | 'follow_up') => void
  focusInput: () => void
}) {
  const prefix = text.startsWith('/') ? text.trimStart().split(/\s+/, 1)[0] : ''
  const matchesToken = (token: string) =>
    token.startsWith(prefix) &&
    (text.length === prefix.length || !prefix || token === prefix || token.startsWith(prefix + ' '))
  const matching = commands.filter(
    command => !command.aliasOf && (matchesToken(command.name) || Boolean(command.aliases?.some(matchesToken))),
  )
  const incomplete = commands.find(command => command.requiresArguments && !command.disabled && command.name === text.trim())
  return (
    <ComposerSelectionShell
      selection={selection}
      title="命令菜单"
      align="full"
      onClose={() => selection.close({
        restoreFocus: selection.isSheet ? 'textarea' : selection.commandTrigger === 'plus' ? 'trigger' : 'textarea',
        dismissCommand: true,
      })}
    >
      <div className="chat-command-grid">
        {matching.map(command => (
          <button
            type="button"
            className="editor-button"
            key={command.name}
            disabled={command.disabled}
            onClick={() => {
              if (command.requiresArguments) {
                onPrepareCommand(command)
                return
              }
              selection.close({ restoreFocus: false, dismissCommand: true })
              focusInput()
              const resolved = resolveCommand(text, [command])
              if (resolved) onCommand(command.name, resolved.fullText)
              else onCommand(command.name)
            }}
          >
            <span>{command.label}</span>{' '}
            <span className="menu-note font-mono">
              {command.name}
              {command.aliases?.length ? `（别名 ${command.aliases.join('、')}）` : ''}
            </span>
            {command.disabledReason && <small className="block">{command.disabledReason}</small>}
          </button>
        ))}
        {looksLikeSlashCommand(text) && !resolveCommand(text, commands) && (
          <div className="chat-command-fallback">
            {text.trim() !== '/' && (
              <p className="selection-status-note">
                {incomplete
                  ? '填写任务目标后发送'
                  : commands.some(c => c.disabled && c.name === text.trim().split(/\s+/, 1)[0]) || text.trim() === '/accept'
                    ? '此命令在当前会话状态下不可用'
                    : '无匹配命令'}
              </p>
            )}
            {text.trim() !== '/' && !incomplete && (
              <button
                type="button"
                className="editor-button"
                disabled={sendDisabled}
                onClick={() => {
                  selection.close({ restoreFocus: false, dismissCommand: true })
                  onSendOrdinary(activeIntent)
                }}
              >
                作为普通消息发送
              </button>
            )}
          </div>
        )}
      </div>
    </ComposerSelectionShell>
  )
}

export function prepareCommandText(text: string, command: ChatCommand, commands: ChatCommand[]): string {
  const current = text.trimStart()
  const token = current.trimEnd().split(/\s+/, 1)[0] ?? ''
  const existing = commands.find(item => item.requiresArguments && item.name === token)
  const matchesCommandOrAlias =
    command.name.startsWith(token) || Boolean(command.aliases?.some(alias => alias.startsWith(token)))
  const target = existing
    ? current.slice(existing.name.length).trimStart()
    : token === current.trimEnd() && token.startsWith('/') && matchesCommandOrAlias
      ? ''
      : current
  return `${command.name} ${target}`
}

export function ComposerSelectionHost({
  selection,
  text,
  commands,
  canAttach = false,
  hasAttachments = false,
  pending,
  ready,
  active = false,
  intent = 'send',
  plusItems,
  onPickFiles,
  onText,
  onCommand,
  onSend,
  permissionPanel,
  modelPanel,
  workflowPanel,
}: {
  selection: ComposerSelectionController
  text: string
  commands: ChatCommand[]
  canAttach?: boolean
  hasAttachments?: boolean
  pending: boolean
  ready: boolean
  active?: boolean
  intent?: 'send' | 'steer' | 'follow_up'
  plusItems?: ReactNode
  onPickFiles?: () => void
  onText: (text: string) => void
  onCommand: (command: string, fullText?: string) => void
  onSend: (intent: 'send' | 'steer' | 'follow_up') => void
  permissionPanel?: { title: string; subtitle?: string; content: ReactNode }
  modelPanel?: { title: string; subtitle?: string; content: ReactNode }
  workflowPanel?: ReactNode
}) {
  const focusInput = () => {
    const el = selection.textareaRef.current
    if (!el) return
    el.focus()
    const end = el.value.length
    el.setSelectionRange(end, end)
  }
  const prepareCommand = (command: ChatCommand) => {
    onText(prepareCommandText(text, command, commands))
    selection.close({ restoreFocus: 'textarea-end', dismissCommand: true })
    selection.textareaRef.current?.focus()
  }
  const workflow = commands.find(command => command.name === '/workflow' && command.requiresArguments)
  const incomplete = commands.find(command => command.requiresArguments && !command.disabled && command.name === text.trim())
  const sendDisabled = pending || !ready || (!text.trim() && !hasAttachments) || !!incomplete

  if (selection.activePanel === 'permission' && permissionPanel) {
    return (
      <ComposerSelectionShell
        selection={selection}
        title={permissionPanel.title}
        subtitle={permissionPanel.subtitle}
        align="left"
      >
        {permissionPanel.content}
      </ComposerSelectionShell>
    )
  }
  if (selection.activePanel === 'model' && modelPanel) {
    return (
      <ComposerSelectionShell
        selection={selection}
        title={modelPanel.title}
        subtitle={modelPanel.subtitle}
        align="right"
      >
        {modelPanel.content}
      </ComposerSelectionShell>
    )
  }
  if (selection.activePanel === 'plus') {
    return (
      <ComposerPlusPanel
        selection={selection}
        canAttach={canAttach}
        pending={pending}
        text={text}
        shortcuts={<CommandShortcuts commands={commands} selection={selection} onCommand={onCommand} />}
        workflow={workflow}
        plusItems={plusItems}
        onPickFiles={onPickFiles}
        onText={onText}
        onPrepareWorkflow={prepareCommand}
        focusInput={focusInput}
      />
    )
  }
  if (selection.activePanel === 'command') {
    return (
      <ComposerCommandPanel
        selection={selection}
        text={text}
        commands={commands}
        sendDisabled={sendDisabled}
        activeIntent={active ? intent : 'send'}
        onCommand={onCommand}
        onPrepareCommand={prepareCommand}
        onSendOrdinary={onSend}
        focusInput={focusInput}
      />
    )
  }
  if (selection.activePanel === 'workflow') {
    return <>{workflowPanel}</>
  }
  return null
}

/**
 * One input container: attachment previews above the text, the textarea, and
 * a responsive toolbar — ＋ menu, permission, on-demand mode tags,
 * character hint, model entry, stop and the round send button.
 * Selection panels render in the shared selection slot above the composer
 * (or inline when mounted standalone in tests).
 */
export function ChatComposer({
  text,
  onText,
  onSend,
  active,
  running,
  stopping,
  pending,
  ready,
  capabilities,
  commands,
  onCommand,
  onStop,
  stopLabel = '停止运行',
  stoppingLabel = '正在停止…',
  stopDisabledReason,
  primaryControl,
  hasAttachments = false,
  onFiles,
  canAttach = false,
  onPickFiles,
  plusItems,
  tags,
  permissionControl,
  modelControl,
  accessories,
  textareaRef,
  selection: externalSelection,
  intentValue,
  onIntentChange,
  placeholder = '描述任务，或输入 / 查看命令',
}: {
  accessories?: ReactNode
  permissionControl?: ReactNode
  modelControl?: ReactNode
  tags?: ReactNode
  placeholder?: string
  plusItems?: ReactNode
  canAttach?: boolean
  onPickFiles?: () => void
  hasAttachments?: boolean
  onFiles?: (files: File[]) => void
  text: string
  onText: (text: string) => void
  onSend: (intent: 'send' | 'steer' | 'follow_up') => void
  active: boolean
  running?: boolean
  stopping?: boolean
  stopLabel?: string
  stoppingLabel?: string
  stopDisabledReason?: string
  pending: boolean
  ready: boolean
  capabilities: ChatCapabilities
  commands: ChatCommand[]
  onCommand: (command: string, fullText?: string) => void
  onStop: () => void
  textareaRef?: RefObject<HTMLTextAreaElement | null>
  selection?: ComposerSelectionController
  intentValue?: 'steer' | 'follow_up'
  onIntentChange?: (intent: 'steer' | 'follow_up') => void
  primaryControl?: ComposerPrimaryControl
}) {
  const composing = useRef(false)
  const [localIntent, setLocalIntent] = useState<'steer' | 'follow_up'>('follow_up')
  const intent = intentValue ?? localIntent
  const setIntent = (next: 'steer' | 'follow_up') => {
    setLocalIntent(next)
    onIntentChange?.(next)
  }
  const [dragging, setDragging] = useState(false)
  const dragDepth = useRef(0)
  const localSelection = useComposerSelection({ externalTextareaRef: textareaRef })
  const selection = externalSelection ?? localSelection
  const hostedExternally = externalSelection !== undefined
  const inputRef = textareaRef ?? selection.textareaRef

  // Keep slash-triggered command panel synchronized when text clears externally.
  useEffect(() => {
    if (!looksLikeSlashCommand(text) && selection.activePanel === 'command' && selection.commandTrigger === 'slash') {
      selection.close({ restoreFocus: false, dismissCommand: false })
    }
  }, [text, selection])

  const focusInput = () => {
    const el = inputRef.current
    if (!el) return
    el.focus()
    const end = el.value.length
    el.setSelectionRange(end, end)
  }

  const prepareCommand = (command: ChatCommand) => {
    onText(prepareCommandText(text, command, commands))
    selection.close({ restoreFocus: 'textarea-end', dismissCommand: true })
    inputRef.current?.focus()
  }

  const isRunning = running ?? false
  const isStopping = stopping ?? false
  const workflow = commands.find(command => command.name === '/workflow' && command.requiresArguments)
  const incomplete = commands.find(command => command.requiresArguments && !command.disabled && command.name === text.trim())
  const limit = capabilities.limits.text_chars
  const remaining = charHintRemaining(limit, text.length)
  const sendDisabled = pending || (!ready && !resolveCommand(text, commands)?.command.shortcut) || (!text.trim() && !hasAttachments) || !!incomplete
  const sendLabel = pending ? '发送中…' : active ? '提交补充' : '发送'

  const send = () => {
    if (sendDisabled) return
    const resolved = resolveCommand(text, commands)
    if (resolved) {
      selection.close({ restoreFocus: false, dismissCommand: true })
      onCommand(resolved.command.name, resolved.fullText)
      return
    }
    if (looksLikeSlashCommand(text)) {
      selection.open('command', { commandTrigger: 'slash' })
      return
    }
    onSend(active ? intent : 'send')
  }

  const dragAccepted = !!onFiles && !pending

  return (
    <div className="chat-composer-wrap">
      {!hostedExternally && selection.activePanel === 'plus' && (
        <ComposerPlusPanel
          selection={selection}
          canAttach={canAttach}
          pending={pending}
          text={text}
          shortcuts={<CommandShortcuts commands={commands} selection={selection} onCommand={onCommand} />}
          workflow={workflow}
          plusItems={plusItems}
          onPickFiles={onPickFiles}
          onText={onText}
          onPrepareWorkflow={prepareCommand}
          focusInput={focusInput}
        />
      )}
      {!hostedExternally && selection.activePanel === 'command' && (
        <ComposerCommandPanel
          selection={selection}
          text={text}
          commands={commands}
          sendDisabled={sendDisabled}
          activeIntent={active ? intent : 'send'}
          onCommand={onCommand}
          onPrepareCommand={prepareCommand}
          onSendOrdinary={onSend}
          focusInput={focusInput}
        />
      )}
      <div
        className="chat-composer"
        onDragEnter={e => {
          if (!dragAccepted) return
          e.preventDefault()
          dragDepth.current++
          setDragging(true)
        }}
        onDragOver={e => {
          if (dragAccepted) e.preventDefault()
        }}
        onDragLeave={() => {
          if (!dragAccepted) return
          dragDepth.current = Math.max(0, dragDepth.current - 1)
          if (!dragDepth.current) setDragging(false)
        }}
        onDrop={e => {
          if (!dragAccepted) return
          e.preventDefault()
          dragDepth.current = 0
          setDragging(false)
          onFiles!(Array.from(e.dataTransfer.files))
        }}
      >
        {accessories}
        <textarea
          ref={inputRef}
          aria-label="消息输入"
          placeholder={placeholder}
          rows={1}
          maxLength={capabilities.limits.text_chars}
          onClick={() => selection.handleTextareaClick()}
          onPaste={event => {
            const files = Array.from(event.clipboardData.items)
              .filter(item => item.kind === 'file')
              .flatMap(item => {
                const file = item.getAsFile()
                return file ? [file] : []
              })
            if (files.length && onFiles && !pending) {
              event.preventDefault()
              onFiles(files)
            }
          }}
          value={text}
          onChange={event => {
            const nextValue = event.target.value
            selection.resetCommandDismissed()
            onText(nextValue)
            if (looksLikeSlashCommand(nextValue)) {
              selection.open('command', { commandTrigger: 'slash' })
            } else if (selection.activePanel === 'command' && selection.commandTrigger === 'slash') {
              selection.close({ restoreFocus: false, dismissCommand: false })
            }
          }}
          onCompositionStart={() => {
            composing.current = true
          }}
          onCompositionEnd={() => {
            composing.current = false
          }}
          onKeyDown={event => {
            if (event.key === 'ArrowDown' && !selection.activePanel) {
              const firstFileBtn = event.currentTarget.closest('.chat-composer')?.querySelector<HTMLButtonElement>('.attachment-file-menu button:not(:disabled)')
              if (firstFileBtn) {
                event.preventDefault()
                firstFileBtn.focus()
                return
              }
            }
            if (
              shouldSend(
                { ...event, isComposing: event.nativeEvent.isComposing, keyCode: event.nativeEvent.keyCode },
                composing.current,
              )
            ) {
              event.preventDefault()
              send()
            }
          }}
        />
        {dragging && (
          <div className="composer-drop-hint" aria-hidden="true">
            松开以添加附件
          </div>
        )}
        <div className="composer-toolbar">
          <div className="composer-plus">
            <button
              ref={selection.plusTriggerRef}
              type="button"
              className="composer-plus-toggle"
              aria-label="添加内容"
              aria-expanded={selection.activePanel === 'plus'}
              aria-controls={selection.activePanel === 'plus' ? selection.regionId : undefined}
              title="附件、文件引用、执行方式与命令"
              onClick={() => selection.toggle('plus')}
            >
              <PlusIcon />
            </button>
          </div>
          {permissionControl}
          {active && (
            <select
              aria-label="运行中输入方式"
              className="composer-intent editor-button"
              value={intent}
              onChange={e => setIntent(e.target.value as typeof intent)}
            >
              <option value="follow_up">完成后执行</option>
              <option value="steer">运行中补充 / 纠正</option>
            </select>
          )}
          {tags}
          <span className="composer-toolbar-break" aria-hidden="true" />
          <span className="composer-toolbar-end">
            {remaining !== null && (
              <span
                className={`composer-char-hint${text.length >= limit ? ' is-limit' : ''}`}
                role="status"
              >
                {text.length >= limit ? '已达字数上限' : `剩余 ${remaining} 字`}
              </span>
            )}
            {modelControl}
            <span className="composer-submit">
              {primaryControl &&
                (() => {
                  const disabled = primaryControl.settling || primaryControl.disabledReason !== null
                  const reason = primaryControl.settling ? primaryControl.label : primaryControl.disabledReason
                  const hint = primaryControl.kind === 'pause' ? '暂停' : '继续'
                  const label = reason ?? hint
                  return (
                    <button
                      type="button"
                      className="composer-pause editor-button"
                      disabled={disabled}
                      onClick={primaryControl.onTrigger}
                      aria-label={primaryControl.label}
                      title={label}
                    >
                      {primaryControl.kind === 'pause' ? <PauseIcon /> : <ResumeIcon />}
                      <span className="composer-pause-label">{primaryControl.label}</span>
                    </button>
                  )
                })()}
              {isRunning && (
                <button
                  type="button"
                  className="composer-stop editor-button"
                  disabled={isStopping || !!stopDisabledReason}
                  onClick={onStop}
                  aria-label={isStopping ? stoppingLabel : stopLabel}
                  title={stopDisabledReason ?? (isStopping ? stoppingLabel : stopLabel)}
                >
                  <StopIcon />
                </button>
              )}
              <button
                type="button"
                className="composer-send editor-button"
                disabled={sendDisabled}
                onClick={send}
                aria-label={sendLabel}
                title={`${sendLabel} · Enter 发送，Shift+Enter 换行`}
              >
                <SendIcon />
              </button>
            </span>
          </span>
        </div>
      </div>
    </div>
  )
}
