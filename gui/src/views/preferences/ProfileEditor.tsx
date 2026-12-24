import { useEffect, useRef, useState } from 'react'
import {
  PROFILE_NAME_MAX,
  PROFILE_SUMMARY_MAX,
  emptyProfile,
  useProfileDocument,
  validateProfile,
  type Profile,
  type ProfileField,
} from '../../state/preferenceProfile'
import { ProfileListField } from './ProfileListField'

type ProfileDocumentState = ReturnType<typeof useProfileDocument>

const STATUS_TONE: Record<string, 'status' | 'alert'> = {
  saved: 'status',
  unchanged: 'status',
  'refresh-failed': 'status',
  conflict: 'alert',
  error: 'alert',
}

/**
 * One complete draft of the workspace Profile. Summary comes first; empty
 * projects invite a single goal first, and full groups expand on edit with an
 * inline save bar right at the top.
 */
export function ProfileEditor({
  model,
  workspaceName,
  connected = true,
  expandReset = false,
  startEditing = false,
}: {
  model: ProfileDocumentState
  workspaceName: string
  connected?: boolean
  expandReset?: boolean
  startEditing?: boolean
}) {
  const { snapshot, queryError, draft, base, status, message, serverAhead, dirty } = model
  const { edit, discard, save, clear, reload, refresh } = model
  const [editing, setEditing] = useState(startEditing)
  const [confirmClear, setConfirmClear] = useState(false)
  const [fieldErrors, setFieldErrors] = useState<ReturnType<typeof validateProfile>['errors']>({})
  const nameRef = useRef<HTMLInputElement>(null)
  const summaryRef = useRef<HTMLTextAreaElement>(null)
  const listRefs = useRef<Partial<Record<ProfileField, HTMLDivElement | null>>>({})

  useEffect(() => {
    if (startEditing) setEditing(true)
  }, [startEditing])

  useEffect(() => {
    setFieldErrors({})
    setConfirmClear(false)
  }, [snapshot?.revision, base])

  if (queryError && snapshot === null) {
    return (
      <article className="pp-card">
        <h2 className="pp-card-title">项目画像</h2>
        <p className="pp-error" role="alert">{queryError}</p>
        <button type="button" className="pp-button" onClick={refresh}>重新读取</button>
      </article>
    )
  }
  if (snapshot === null) {
    return (
      <article className="pp-card">
        <h2 className="pp-card-title">项目画像</h2>
        <p className="pp-hint" role="status">正在读取项目画像…</p>
      </article>
    )
  }

  const hasProfile = snapshot.profile !== null
  const value: Profile = draft ?? snapshot.profile ?? emptyProfile()
  const fullFormOpen = editing || (hasProfile && dirty)
  const quickGoal = !hasProfile && !editing ? (value.goals[0] ?? '') : ''

  const set = (patch: Partial<Profile>) => {
    edit({ ...value, ...patch })
    setFieldErrors({})
  }
  const setQuickGoal = (text: string) => {
    setFieldErrors({})
    if (!text.trim()) {
      discard()
      return
    }
    const fallbackName = value.name.trim() || workspaceName.trim() || '当前项目'
    edit({ ...emptyProfile(), name: fallbackName, goals: [text] })
  }
  const focusField = (field: ProfileField) => {
    if (field === 'name') nameRef.current?.focus()
    else if (field === 'summary') summaryRef.current?.focus()
    else listRefs.current[field]?.querySelector<HTMLElement>('textarea, input')?.focus()
  }
  const onSave = async () => {
    const normalized: Profile = !hasProfile && !editing
      ? { ...value, goals: value.goals.map(item => item.trim()).filter(Boolean) }
      : value
    if (normalized !== value) edit(normalized)
    const { errors, first } = validateProfile(normalized)
    setFieldErrors(errors)
    if (first !== null) {
      if (!editing) setEditing(true)
      focusField(first)
      return
    }
    const ok = await save()
    if (ok) setEditing(false)
  }
  const onDiscard = () => {
    discard()
    setFieldErrors({})
    setEditing(false)
  }
  const beginFullEdit = () => {
    if (!hasProfile && draft === null) {
      edit({ ...emptyProfile(), name: workspaceName.trim() })
    }
    setEditing(true)
  }
  const tone = STATUS_TONE[status]
  const listFields = [
    ['tech_stack', '技术栈', false, '例如 Python 3.12', '添加技术栈'],
    ['goals', '项目目标', true, '每条一个目标', '添加目标'],
    ['constraints', '项目约束', true, '每条一个约束', '添加约束'],
    ['conventions', '项目约定', true, '每条一个约定', '添加约定'],
  ] as const

  return (
    <article className="pp-card">
      <header className="pp-card-head">
        <h2 className="pp-card-title">项目画像</h2>
        <div className="pp-savebar-actions">
          {!fullFormOpen ? (
            <button type="button" className="pp-button" aria-label="编辑项目画像" onClick={beginFullEdit}>
              {hasProfile ? '编辑' : '完整编辑'}
            </button>
          ) : (
            !dirty && (
              <button type="button" className="pp-button" onClick={() => setEditing(false)}>
                完成预览
              </button>
            )
          )}
        </div>
      </header>

      {(dirty || fullFormOpen) && (
        <div className="pp-savebar" role="region" aria-label="项目画像保存操作">
          <span className={`pp-hint ${dirty ? 'is-dirty' : ''}`}>{dirty ? '有未保存修改' : ''}</span>
          <div className="pp-savebar-actions">
            <button type="button" className="pp-button" disabled={!dirty || status === 'saving'} onClick={onDiscard}>
              放弃修改
            </button>
            <button type="button" className="pp-button pp-primary" disabled={!dirty || status === 'saving' || !connected} onClick={() => void onSave()}>
              保存项目画像
            </button>
          </div>
        </div>
      )}

      {serverAhead && (
        <p className="pp-notice" role="status">
          服务端有更新；你的草稿未被覆盖。可先重新读取比较最新值。
        </p>
      )}
      {status === 'saving' && <p className="pp-hint" role="status">正在保存…</p>}
      {tone !== undefined && message !== '' && (
        <p className={tone === 'alert' ? 'pp-error' : 'pp-hint'} role={tone}>
          {message}
          {status === 'refresh-failed' && (
            <button type="button" className="pp-button" onClick={() => void reload()}>重新读取</button>
          )}
          {status === 'conflict' && (
            <button type="button" className="pp-button" onClick={() => void reload()}>采用最新值</button>
          )}
        </p>
      )}

      {!hasProfile && !fullFormOpen && (
        <div className="pp-field">
          <p className="pp-hint">尚未建立项目画像，可先补一句项目目标，其余分组需要时再展开编辑。</p>
          <label className="pp-field">
            <span className="pp-field-title">项目目标</span>
            <input
              className="pp-input"
              aria-label="先补一句项目目标"
              placeholder="例如：保持测试与类型检查全绿"
              value={quickGoal}
              maxLength={512}
              onChange={event => setQuickGoal(event.target.value)}
            />
          </label>
          {fieldErrors.goals && <span className="pp-error" role="alert">{fieldErrors.goals}</span>}
        </div>
      )}

      {hasProfile && !fullFormOpen && (
        <div className="pp-field" aria-label="项目画像只读摘要">
          <p className="pp-pref-statement">{value.name}</p>
          {value.summary && <p className="pp-hint">{value.summary}</p>}
          {listFields.map(([field, label]) => value[field].length > 0 && (
            <section key={field} className="pp-field">
              <h3 className="pp-field-title">{label}</h3>
              <ul className="pp-list">
                {value[field].map((item, index) => (
                  <li key={`${index}:${item}`} className="pp-list-row">
                    <span className="pp-list-text">{item}</span>
                  </li>
                ))}
              </ul>
            </section>
          ))}
        </div>
      )}

      {fullFormOpen && (
        <>
          <label className="pp-field">
            <span className="pp-field-title">项目名称</span>
            <input
              ref={nameRef}
              className="pp-input"
              aria-label="项目名称"
              value={value.name}
              maxLength={PROFILE_NAME_MAX}
              aria-invalid={fieldErrors.name !== undefined}
              onChange={event => set({ name: event.target.value })}
            />
            {fieldErrors.name && <span className="pp-error" role="alert">{fieldErrors.name}</span>}
          </label>

          <label className="pp-field">
            <span className="pp-field-title">项目概述（选填）</span>
            <textarea
              ref={summaryRef}
              className="pp-input"
              aria-label="项目概述"
              rows={2}
              value={value.summary ?? ''}
              maxLength={PROFILE_SUMMARY_MAX}
              aria-invalid={fieldErrors.summary !== undefined}
              onChange={event => set({ summary: event.target.value })}
            />
            {fieldErrors.summary && <span className="pp-error" role="alert">{fieldErrors.summary}</span>}
          </label>

          {listFields.map(([field, label, multiline, placeholder, addLabel]) => (
            <div key={field} ref={node => { listRefs.current[field] = node }}>
              <ProfileListField
                label={label}
                items={value[field]}
                error={fieldErrors[field]}
                multiline={multiline}
                placeholder={placeholder}
                addLabel={addLabel}
                onChange={items => set({ [field]: items } as Partial<Profile>)}
              />
            </div>
          ))}
        </>
      )}

      {(hasProfile || expandReset) && (
        <details className="pp-more" open={expandReset || undefined} data-anchor="reset">
          <summary>更多操作</summary>
          {!confirmClear ? (
            <button type="button" className="pp-button" disabled={snapshot.profile === null || status === 'saving' || !connected} onClick={() => setConfirmClear(true)}>
              清空项目画像
            </button>
          ) : (
            <div className="pp-confirm">
              <p>清空当前工作区的项目画像？偏好规则会保留。</p>
              {dirty && <p className="pp-hint">这也会丢弃你当前的草稿。</p>}
              <button type="button" className="pp-button pp-danger" onClick={() => { setConfirmClear(false); void clear() }}>
                确认清空
              </button>
              <button type="button" className="pp-button" onClick={() => setConfirmClear(false)}>取消</button>
            </div>
          )}
        </details>
      )}
    </article>
  )
}
