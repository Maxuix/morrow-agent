import '../../styles/preferences.css'
import { useEffect, useMemo, useState, useRef } from 'react'
import type { ApiClient } from '../../api/client'
import type { Knowledge, LearningPage, ManagedStatus } from '../../api/management'
import type { DirtyGuard, KnowledgeFocus } from '../../state/navigation'
import { Card, CursorPager, FieldList } from '../management/components'
import { useKnowledgeAction } from '../LearningOperations'
import { CandidateCard, ProposalCard } from '../LearningManager'
import { buttonClass, fieldClass } from '../management/styles'
import type { Mutate } from '../management/types'
import { candidateSourceLabel, type CandidateSourceFields } from './source'

const CATEGORIES = ['architecture', 'convention', 'decision', 'environment', 'domain', 'other'] as const
const CATEGORY_LABELS: Record<string, string> = {
  architecture: '架构',
  convention: '约定',
  decision: '决策',
  environment: '环境',
  domain: '领域',
  other: '其他',
}
const STATUS_LABELS: Record<string, string> = {
  active: '已启用',
  disabled: '已停用',
  disputed: '有争议',
  deleted: '已删除',
}

type KnowledgeItem = Knowledge | {
  head: { knowledge_id: string; semantic_key: string; category: string; status: ManagedStatus; row_version: number }
  current_revision?: { statement: string } | null
  revision?: { statement: string } | null
  evidence_count?: number
  evidence?: Knowledge['evidence']
  timeline?: Knowledge['timeline']
}

type CandidateRow = {
  expired?: boolean
  candidate_id: string
  candidate_type: string
  semantic_key: string
  status: string
} & CandidateSourceFields

type KnowledgePage = { items: KnowledgeItem[]; next_cursor: string | null }
type CandidatePage = { items: CandidateRow[]; next_cursor: string | null }

const MODE_LABELS: Record<string, string> = {
  off: '关闭',
  review_only: '审阅后决定',
  explicit_auto: '自动学习（不可用）',
}

const CANDIDATE_TYPE_LABELS: Record<string, string> = {
  profile: '项目画像',
  project_knowledge: '项目知识',
  skill_candidate: '技能候选',
}

const CANDIDATE_STATUS_LABELS: Record<string, string> = {
  proposed: '待审阅',
  accepted: '已接受',
  edited_and_accepted: '已编辑并接受',
  rejected: '已拒绝',
  promoting: '写入中',
  expired: '已过期',
  superseded: '已被替代',
}

function statementOf(item: KnowledgeItem): string {
  if (item.revision?.statement) return item.revision.statement
  if ('current_revision' in item) return item.current_revision?.statement ?? ''
  return ''
}

function knowledgeSource(item: KnowledgeItem): string {
  if (!item.evidence) return 'evidence_count' in item && item.evidence_count !== undefined
    ? `来源 ${item.evidence_count} 条 · 详情尚未加载` : '来源尚未加载'
  const evidence = item.evidence
  if (evidence.length === 0) return '尚无来源记录'
  const kinds = [...new Set(evidence.map(row => row.source_kind).filter(Boolean))]
  return `来源 ${evidence.length} 条${kinds.length ? ` · ${kinds.join('、')}` : ''}`
}

function knowledgeActions(status: string): { action: string; label: string }[] {
  if (status === 'active') return [
    { action: 'disable', label: '停用' },
    { action: 'dispute', label: '标记争议' },
    { action: 'delete', label: '删除' },
  ]
  if (status === 'disabled') return [
    { action: 'enable', label: '启用' },
    { action: 'delete', label: '删除' },
  ]
  if (status === 'disputed') return [{ action: 'delete', label: '删除' }]
  return []
}

function areaFromFocus(focus?: KnowledgeFocus): 'records' | 'learning' | 'promotions' {
  if (focus === 'learning' || focus === 'add') return 'learning'
  if (focus === 'promotions') return 'promotions'
  return 'records'
}

export function KnowledgeLibraryPage({
  client,
  workspaceId,
  connected,
  mutate,
  refresh,
  onChanged,
  focus,
  registerGuard,
}: {
  client: ApiClient
  workspaceId?: string
  connected: boolean
  mutate: Mutate
  refresh: number
  onChanged: () => void
  focus?: KnowledgeFocus
  registerGuard?: (guard: DirtyGuard) => () => void
}) {
  const [area, setArea] = useState<'records' | 'learning' | 'promotions'>(() => areaFromFocus(focus))
  useEffect(() => { setArea(areaFromFocus(focus)) }, [focus])
  return (
    <div className="asset-page" data-workspace={workspaceId ?? ''}>

      <nav className="asset-subnav" aria-label="知识库分区">
        {([
          ['records', '已记住'],
          ['learning', '待审阅'],
          ['promotions', '历史'],
        ] as const).map(([id, label]) => (
          <button key={id} type="button" className={buttonClass} aria-pressed={area === id} onClick={() => setArea(id)}>
            {label}
          </button>
        ))}
      </nav>
      {area === 'records' && <KnowledgeRecords client={client} connected={connected} mutate={mutate} refresh={refresh} onReview={() => setArea('learning')} />}
      {area === 'learning' && <LearningSecondary client={client} connected={connected} mutate={mutate} refresh={refresh} onChanged={onChanged} registerGuard={registerGuard} />}
      {area === 'promotions' && <PromotionSecondary client={client} refresh={refresh} onChanged={onChanged} />}
    </div>
  )
}

function useCursorPagination() {
  const [cursor, setCursor] = useState<string | undefined>()
  const [history, setHistory] = useState<(string | undefined)[]>([])
  return {
    cursor,
    hasPrev: history.length > 0,
    reset: () => { setCursor(undefined); setHistory([]) },
    onPrev: () => { setCursor(history.at(-1)); setHistory(rows => rows.slice(0, -1)) },
    onNext: (next: string | null | undefined) => {
      if (next) { setHistory(rows => [...rows, cursor]); setCursor(next) }
    },
  }
}

function KnowledgeRecords({
  client, connected, mutate, refresh, onReview,
}: {
  client: ApiClient
  connected: boolean
  mutate: Mutate
  refresh: number
  onReview: () => void
}) {
  const [status, setStatus] = useState('')
  const [category, setCategory] = useState('')
  const [query, setQuery] = useState('')
  const [deleted, setDeleted] = useState(false)
  const pager = useCursorPagination()
  const [page, setPage] = useState<KnowledgePage>({ items: [], next_cursor: null })
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    let alive = true
    setLoading(true)
    setPage({ items: [], next_cursor: null })
    void client.knowledgeQuery<KnowledgePage>('knowledge', {
      status: status || undefined,
      category: category || undefined,
      include_deleted: deleted,
      cursor: pager.cursor,
    }).then(value => { if (alive) { setPage({ items: value.items ?? [], next_cursor: value.next_cursor ?? null }); setError(''); setLoading(false) } }, err => { if (alive) { setError((err as Error).message); setLoading(false) } })
    return () => { alive = false }
  }, [client, refresh, status, category, deleted, pager.cursor])

  const visible = useMemo(() => {
    const items = page.items ?? []
    const needle = query.trim().toLowerCase()
    if (!needle) return items
    return items.filter(item => {
      const text = `${item.head.semantic_key} ${statementOf(item)}`.toLowerCase()
      return text.includes(needle)
    })
  }, [page.items, query])

  const hasServerFilter = Boolean(status || category || deleted)
  const hasPageQuery = query.trim() !== ''
  const showPager = pager.hasPrev || Boolean(page.next_cursor)

  return (
    <section className="asset-section" aria-label="已记住的知识">
      <header className="pp-card-head">
        <button type="button" className="pp-button pp-primary" disabled={!connected} onClick={onReview}>审阅候选</button>
      </header>
      <div className="pp-toolbar">
        <label className="pp-field pp-grow">
          <span className="pp-field-title">筛选本页</span>
          <input className="pp-input" aria-label="检索知识" placeholder="按正文或语义键筛选本页（仅作用于当前页）" value={query} onChange={event => setQuery(event.target.value)} />
        </label>
        <label className="pp-field">
          <span className="pp-field-title">状态</span>
          <select className={fieldClass} aria-label="知识状态" value={status} onChange={event => { setStatus(event.target.value); pager.reset() }}>
            <option value="">全部可见</option>
            {['active', 'disabled', 'disputed', 'deleted'].map(value => <option key={value} value={value}>{STATUS_LABELS[value]}</option>)}
          </select>
        </label>
        <label className="pp-field">
          <span className="pp-field-title">类别</span>
          <select className={fieldClass} aria-label="知识类别" value={category} onChange={event => { setCategory(event.target.value); pager.reset() }}>
            <option value="">全部类别</option>
            {CATEGORIES.map(value => <option key={value} value={value}>{CATEGORY_LABELS[value]}</option>)}
          </select>
        </label>
        <label className="text-sm"><input type="checkbox" checked={deleted} onChange={event => { setDeleted(event.target.checked); pager.reset() }} /> 包括已删除</label>
      </div>
      {hasPageQuery && <p className="pp-hint">文本检索仅筛选当前页已加载条目；全库筛选请使用状态或类别。</p>}
      {error && <p role="alert">{error}</p>}
      {loading && <p className="pp-hint" role="status">正在读取知识…</p>}
      {visible.filter(item => item?.head).map(item => (
        <KnowledgeRecordCard key={item.head.knowledge_id + ":" + item.head.row_version} client={client} item={item} connected={connected} mutate={mutate} />
      ))}
      {!loading && !visible.length && (
        <p className="pp-hint">
          {hasPageQuery && page.items.length > 0
            ? '本页无匹配结果，不代表全库为空。'
            : hasServerFilter || pager.hasPrev
              ? '当前筛选条件下没有记录。'
              : '知识库尚未记住任何内容。'}
          {(hasPageQuery || hasServerFilter) && (
            <button type="button" className={buttonClass} onClick={() => { setQuery(''); setStatus(''); setCategory(''); setDeleted(false); pager.reset() }}>
              清除筛选
            </button>
          )}
        </p>
      )}
      {showPager && (
        <CursorPager
          hasPrev={pager.hasPrev}
          hasNext={Boolean(page.next_cursor)}
          onPrev={pager.onPrev}
          onNext={() => pager.onNext(page.next_cursor)}
        />
      )}
    </section>
  )
}

function KnowledgeRecordCard({ client, item, connected, mutate }: { client: ApiClient; item: KnowledgeItem; connected: boolean; mutate: Mutate }) {
  const [detail, setDetail] = useState<Knowledge>()
  const [issue, setIssue] = useState('')
  const status = item.head.status
  const [pending, setPending] = useState(false)
  async function loadEvidence(cursor?: string) {
    setPending(true)
    try {
      const row = await client.knowledgeQuery<Knowledge>('knowledge', { identity: item.head.knowledge_id, cursor })
      if (row.head.row_version !== item.head.row_version) throw new Error('知识已更新，请刷新后查看。')
      setDetail(cursor && detail ? { ...row, timeline: [...row.timeline, ...detail.timeline] } : row)
      setIssue('')
    } catch (e) { setIssue((e as Error).message) } finally { setPending(false) }
  }
  const evidence = detail?.evidence ?? item.evidence
  const [confirm, setConfirm] = useState<string | null>(null)
  const run = (action: string) => {
    if (action === 'delete' && confirm !== 'delete') { setConfirm('delete'); return }
    void mutate('knowledge', { action, expected_row_version: item.head.row_version }, item.head.knowledge_id)
    setConfirm(null)
  }
  return (
    <Card title={item.head.semantic_key}>
      <p>{statementOf(item) || '正文不可用'}</p>
      <p className="text-xs text-secondary">
        {CATEGORY_LABELS[item.head.category] ?? item.head.category} · {STATUS_LABELS[status] ?? status} · {knowledgeSource(detail ?? item)}
      </p>
      {!evidence && <button type="button" className={buttonClass} disabled={pending} onClick={() => void loadEvidence()}>查看来源</button>}
      {issue && <p role="alert">{issue}</p>}
      {!!detail?.timeline?.length && <details>
        <summary>修订历史（已加载 {detail.timeline.length} 条）</summary>
        {detail.next_cursor && <button type="button" className={buttonClass} disabled={pending}
          onClick={() => void loadEvidence(detail.next_cursor ?? undefined)}>加载更早修订</button>}
        <ol>{detail.timeline.map(row => <li key={row.knowledge_revision_id}>
          第 {row.revision} 版 · {row.statement}
        </li>)}</ol>
      </details>}
      {evidence && evidence.length > 0 && (
        <ul className="asset-evidence">
          {evidence.map(row => (
            <li key={row.evidence_id}>{row.source_kind}{row.excerpt_redacted ? ` · ${row.excerpt_redacted}` : ''}</li>
          ))}
        </ul>
      )}
      <div className="flex flex-wrap gap-2">
        {knowledgeActions(status).map(entry => (
          <button key={entry.action} type="button" className={buttonClass} disabled={!connected} onClick={() => run(entry.action)}>
            {entry.label}
          </button>
        ))}
      </div>
      {confirm === 'delete' && (
        <p className="pp-hint" role="status">
          删除后普通列表不再显示，历史修订保留。
          <button type="button" className="pp-button pp-danger" onClick={() => run('delete')}>确认删除</button>
          <button type="button" className="pp-button" onClick={() => setConfirm(null)}>取消</button>
        </p>
      )}
    </Card>
  )
}

function LearningSecondary({
  client, connected, mutate, refresh, onChanged, registerGuard,
}: {
  client: ApiClient
  connected: boolean
  mutate: Mutate
  refresh: number
  onChanged: () => void
  registerGuard?: (guard: DirtyGuard) => () => void
}) {
  const { act, busy, message } = useKnowledgeAction(client, onChanged)
  const [policy, setPolicy] = useState<{ mode: string; row_version: number } | null>(null)
  const [statusCounts, setStatusCounts] = useState<{ pending_reviews?: number; proposed_candidates?: number } | null>(null)
  const [type, setType] = useState('')
  const [status, setStatus] = useState('proposed')
  const pager = useCursorPagination()
  const [page, setPage] = useState<CandidatePage>({ items: [], next_cursor: null })
  const [selected, setSelected] = useState<LearningPage['candidates'][number] | null>(null)
  const [error, setError] = useState('')
  const [proposals, setProposals] = useState<LearningPage['proposals']>([])
  const [loading, setLoading] = useState(true)

  const generation = useRef(0)
  const proposalPager = useCursorPagination()
  const [proposalNext, setProposalNext] = useState<string | null>(null)
  const [proposalError, setProposalError] = useState('')
  const [retry, setRetry] = useState(0)
  const reset = () => { generation.current++; pager.reset(); setSelected(null) }
  useEffect(() => {
    let alive = true
    setPolicy(null)
    void client.knowledgeQuery<{ policy: { mode: string; row_version: number }; pending_reviews?: number; proposed_candidates?: number }>('learning-status')
      .then(value => { if (alive) { setPolicy(value.policy); setStatusCounts(value) } }, err => { if (alive) setError((err as Error).message) })
    return () => { alive = false }
  }, [client, refresh])
  useEffect(() => {
    let alive = true
    setLoading(true)
    setPage({ items: [], next_cursor: null })
    generation.current++
    setSelected(null)
    void client.knowledgeQuery<CandidatePage>('candidates', { status, candidate_type: type, cursor: pager.cursor })
      .then(value => { if (alive) { setPage(value); setError(''); setLoading(false) } }, err => { if (alive) { setError((err as Error).message); setLoading(false) } })
    return () => { alive = false }
  }, [client, refresh, status, type, pager.cursor])
  useEffect(() => {
    let alive = true
    setProposals([])
    setProposalNext(null)
    setProposalError('')
    void client.knowledgeQuery<{ items: LearningPage['proposals']; next_cursor: string | null }>('proposals', { status: 'proposed', cursor: proposalPager.cursor })
      .then(value => { if (alive) { setProposals(value.items ?? []); setProposalNext(value.next_cursor) } },
        () => { if (alive) setProposalError('偏好提议加载失败') })
    return () => { alive = false }
  }, [client, refresh, proposalPager.cursor, retry])

  const inspect = (id: string) => {
    const request = ++generation.current
    setSelected(null)
    void client.knowledgeQuery<LearningPage['candidates'][number]>('candidates', { identity: id })
      .then(value => { if (request === generation.current) setSelected(value) },
        err => { if (request === generation.current) setError((err as Error).message) })
  }

  const showCandidatePager = pager.hasPrev || Boolean(page.next_cursor)

  return (
    <section className="asset-section space-y-4" aria-label="待审阅候选与学习设置">
      <Card title="学习设置">
        <p className="pp-hint">普通任务对话仅作行为线索，不会自动生成项目画像变更。请在项目画像页直接保存。已有明确授权证据的候选仍可审阅。</p>
        {policy && (
          <label className="block text-sm">学习模式
            <select aria-label="学习模式" className={fieldClass} value={policy.mode} disabled={busy || !connected}
              onChange={event => void act('learning', { action: 'mode', mode: event.target.value, expected_row_version: policy.row_version })}>
              <option value="off">{MODE_LABELS.off}</option>
              <option value="review_only">{MODE_LABELS.review_only}</option>
              {policy.mode === 'explicit_auto' && <option value="explicit_auto" disabled>{MODE_LABELS.explicit_auto}</option>}
            </select>
          </label>
        )}
        <FieldList items={[
          { label: '待处理审阅', value: statusCounts?.pending_reviews != null ? String(statusCounts.pending_reviews) : undefined },
          { label: '待审阅候选', value: statusCounts?.proposed_candidates != null ? String(statusCounts.proposed_candidates) : undefined },
        ]} />
      </Card>

      <Card title="待审阅候选">
        <p className="pp-hint">候选在通过审阅前不会生效。点击条目可预览内容、来源与接受后的写入位置。</p>
        <div className="flex flex-wrap gap-2">
          <label className="text-sm">类型
            <select className={fieldClass} aria-label="候选类型" value={type} onChange={event => { setType(event.target.value); reset() }}>
              <option value="">全部类型</option>
              {['profile', 'project_knowledge', 'skill_candidate'].map(value => (
                <option key={value} value={value}>{CANDIDATE_TYPE_LABELS[value] ?? value}</option>
              ))}
            </select>
          </label>
          <label className="text-sm">状态
            <select className={fieldClass} aria-label="候选状态" value={status} onChange={event => { setStatus(event.target.value); reset() }}>
              <option value="">全部状态</option>
              {['proposed', 'accepted', 'edited_and_accepted', 'rejected', 'promoting', 'expired', 'superseded'].map(value => (
                <option key={value} value={value}>{CANDIDATE_STATUS_LABELS[value] ?? value}</option>
              ))}
            </select>
          </label>
        </div>
        {loading && <p className="pp-hint" role="status">正在读取候选…</p>}
        {page.items.map(row => (
          <button type="button" className={`${buttonClass} block w-full text-left`} key={row.candidate_id}
            onClick={() => inspect(row.candidate_id)}>
            {row.semantic_key} · {CANDIDATE_TYPE_LABELS[row.candidate_type] ?? row.candidate_type} · {row.expired && row.status === 'proposed' ? '已过期' : CANDIDATE_STATUS_LABELS[row.status] ?? row.status} · {candidateSourceLabel(row)}
          </button>
        ))}
        {!loading && !page.items.length && (
          <p className="pp-hint">
            {type || status !== 'proposed' ? '当前筛选没有匹配候选。' : '暂无待审阅候选。'}
          </p>
        )}
        {showCandidatePager && (
          <CursorPager
            hasPrev={pager.hasPrev}
            hasNext={Boolean(page.next_cursor)}
            onPrev={pager.onPrev}
            onNext={() => pager.onNext(page.next_cursor)}
          />
        )}
        {selected && <CandidateCard key={`${selected.candidate.candidate_id}:${selected.candidate.row_version}`} item={selected} mutate={mutate} registerGuard={registerGuard} />}
      </Card>

      {proposalError && <p role="alert">{proposalError} <button onClick={() => setRetry(v => v+1)}>重试加载偏好</button></p>}
      {(proposals.length > 0 || proposalPager.hasPrev) && (
        <Card title="行为偏好待审阅">
          {(proposalNext || proposalPager.hasPrev) && <CursorPager hasPrev={proposalPager.hasPrev} hasNext={!!proposalNext} onPrev={proposalPager.onPrev} onNext={() => proposalPager.onNext(proposalNext)} />}
          {proposals.map(row => <ProposalCard key={`${row.proposal_id}:${row.row_version}`} p={row} mutate={mutate} />)}
        </Card>
      )}
      {(error || message) && <p role="status">{error || message}</p>}
    </section>
  )
}

type PromotionRow = {
  operation_id?: string
  activation_id?: string
  reverses_activation_id?: string
  status?: string
  state?: string
  target?: string
  path?: string
  failure_code?: string | null
  row_version?: number
  created_at?: string
  updated_at?: string
}
type PromotionPage = { items: PromotionRow[]; next_cursor: string | null }
type HistoryEntry = {
  kind: 'promotion' | 'activation'
  id: string
  subject: string
  actionSummary: string
  effectiveLabel: string
  needsRecovery: boolean
  active: boolean
  failureCode?: string | null
  timestamp?: string
}

function promotionEntry(row: PromotionRow): HistoryEntry {
  const status = row.status ?? row.state ?? ''
  const needsRecovery = status === 'prepared' || status === 'needs_resolution' || Boolean(row.failure_code)
  const actionSummary =
    status === 'finalized' ? '写入配置完成'
      : status === 'aborted' ? '已终止写入'
        : needsRecovery ? '写入中断，等待恢复'
          : '写入处理中'
  const effectiveLabel =
    status === 'finalized' ? '已写入（请以生效记录为准）' : '未生效'
  return {
    kind: 'promotion',
    id: row.operation_id ?? row.target ?? row.path ?? 'promotion',
    subject: row.target ?? row.path ?? '配置项',
    actionSummary,
    effectiveLabel,
    needsRecovery,
    active: false,
    failureCode: row.failure_code,
    timestamp: row.updated_at ?? row.created_at,
  }
}

function activationEntry(row: PromotionRow): HistoryEntry {
  const state = row.status ?? row.state ?? ''
  const active = state === 'active'
  return {
    kind: 'activation',
    id: row.activation_id ?? row.target ?? row.path ?? 'activation',
    subject: row.target ?? row.path ?? '配置项',
    actionSummary: state === 'reversed' ? '激活后已撤销' : row.reverses_activation_id ? '撤销并恢复配置 · ' + row.reverses_activation_id : active ? '激活配置' : state === 'undone' || state === 'reverted' ? '激活后已撤销' : `配置状态变更（${state || '已记录'}）`,
    effectiveLabel: active ? '目前生效中' : '目前未生效',
    needsRecovery: false,
    active,
    timestamp: row.updated_at ?? row.created_at,
  }
}

function PromotionSecondary({
  client, refresh, onChanged,
}: {
  client: ApiClient
  refresh: number
  onChanged: () => void
}) {
  const { act, busy, message } = useKnowledgeAction(client, onChanged)
  const promotionPager = useCursorPagination()
  const activationPager = useCursorPagination()
  const [next, setNext] = useState<(string | null)[]>([])
  const [entries, setEntries] = useState<HistoryEntry[]>([])
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [error, setError] = useState('')
  const [preview, setPreview] = useState<{ id: string; subject: string; action: string; label: string; lines?: string[] } | null>(null)
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    let alive = true
    setLoading(true)
    setPreview(null)
    setSelectedId(null)
    setEntries([])
    setNext([])
    void Promise.all([
      client.knowledgeQuery<PromotionPage>('promotions', { limit: 50, cursor: promotionPager.cursor }),
      client.knowledgeQuery<PromotionPage>('activations', { limit: 50, cursor: activationPager.cursor }),
    ]).then(([promotions, activations]) => {
      if (!alive) return
      const pItems = Array.isArray(promotions) ? promotions : (promotions.items ?? [])
      const aItems = Array.isArray(activations) ? activations : (activations.items ?? [])
      const merged = [
        ...pItems.map(promotionEntry),
        ...aItems.map(activationEntry),
      ].sort((a, b) => (b.timestamp ?? '').localeCompare(a.timestamp ?? ''))
      setNext([promotions.next_cursor, activations.next_cursor])
      setEntries(merged)
      setError('')
      setLoading(false)
    }, err => {
      if (!alive) return
      setError((err as Error).message)
      setLoading(false)
    })
    return () => { alive = false }
  }, [client, refresh, promotionPager.cursor, activationPager.cursor])

  const recoveryEntries = entries.filter(item => item.needsRecovery)
  const timelineEntries = entries.filter(item => !item.needsRecovery)
  const selected = timelineEntries.find(item => `${item.kind}:${item.id}` === selectedId) ?? null

  return (
    <section className="asset-section space-y-4" aria-label="学习历史与撤销">
      {loading && <p className="pp-hint" role="status">正在读取学习历史…</p>}
      {!loading && !error && entries.length === 0 && (
        <p className="pp-hint" role="status">暂无学习历史或待恢复事项。</p>
      )}

      {[promotionPager, activationPager].map((pager, i) => (pager.hasPrev || next[i]) && (
        <div key={i}>{i ? '激活记录' : '写入记录'}
          <CursorPager hasPrev={pager.hasPrev} hasNext={!!next[i]} onPrev={pager.onPrev} onNext={() => pager.onNext(next[i])} />
        </div>
      ))}
      {recoveryEntries.length > 0 && (
        <section className="rounded-lg border border-subtle p-3 space-y-3" aria-label="需要恢复的异常">
          <h3 className="font-medium">需要恢复的异常（{recoveryEntries.length} 项）</h3>
          <p className="pp-hint">以下推广未完整收尾，请直接核对并选择恢复方式，避免配置处于半写入状态。</p>
          {recoveryEntries.map(entry => (
            <article className="rounded border border-subtle p-3 text-sm space-y-2" key={`rec:${entry.id}`}>
              <p><strong>{entry.subject}</strong> · {entry.actionSummary} · {entry.effectiveLabel}</p>
              {entry.failureCode && <p className="pp-error">失败：{entry.failureCode}</p>}
              <div className="flex flex-wrap gap-2">
                {[['retry', '重试推广'], ['finalize', '完成已写入推广'], ['cancel', '取消未写入推广'], ['abort', '终止冲突推广']].map(([action, label]) => (
                  <button
                    type="button"
                    className={buttonClass}
                    disabled={busy}
                    key={action}
                    onClick={() => setPreview({ id: entry.id, subject: entry.subject, action, label })}
                  >
                    {label}
                  </button>
                ))}
              </div>
            </article>
          ))}
        </section>
      )}

      {timelineEntries.length > 0 && (
        <div className="space-y-2" aria-label="按时间排列的历史记录">
          {timelineEntries.map(entry => {
            const key = `${entry.kind}:${entry.id}`
            const isSelected = selectedId === key
            return (
              <button
                type="button"
                key={key}
                className={`${buttonClass} block w-full text-left`}
                aria-pressed={isSelected}
                onClick={() => {
                  setSelectedId(current => current === key ? null : key)
                  setPreview(null)
                }}
              >
                {entry.subject} · {entry.actionSummary} · {entry.effectiveLabel}{entry.timestamp ? ` · ${entry.timestamp}` : ''}
              </button>
            )
          })}
        </div>
      )}

      {selected && (
        <Card title={`已选中：${selected.subject}`}>
          <FieldList items={[
            { label: '对象', value: selected.subject },
            { label: '操作', value: selected.actionSummary },
            { label: '当前状态', value: selected.effectiveLabel },
            { label: '时间', value: selected.timestamp },
          ]} />
          {selected.kind === 'activation' && selected.active ? (
            <button
              type="button"
              className={buttonClass}
              disabled={busy}
              onClick={() => void client.knowledgeQuery<{ preview?: string[]; expected_revision?: number }>('undo-preview', { identity: selected.id })
                .then(value => setPreview({ id: selected.id, subject: selected.subject, action: 'undo', label: '撤销此激活', lines: value.preview }), err => setError((err as Error).message))}
            >
              预览撤销此激活
            </button>
          ) : (
            <p className="pp-hint">此记录当前未处于生效激活状态，无需撤销。</p>
          )}
        </Card>
      )}

      {preview && (
        <Card title="确认变更与影响">
          <p><strong>对象：</strong>{preview.subject}</p>
          <p><strong>操作：</strong>{preview.label}</p>
          {preview.action === 'undo' && (
            <p className="pp-hint">撤销后会停用本次激活写入的配置内容，并恢复到变更前基线。</p>
          )}
          {preview.lines?.length ? <ul className="asset-evidence">{preview.lines.map(line => <li key={line}>{line}</li>)}</ul> : <p className="pp-hint">未提供变更预览。</p>}
          <div className="flex gap-2">
            <button type="button" className={buttonClass} disabled={busy} onClick={() => void act('learning', preview.action === 'undo'
              ? { action: 'undo', target: preview.id }
              : { action: 'promotion', target: preview.id, recovery_action: preview.action }).then(ok => { if (ok) { setPreview(null); setSelectedId(null) } })}>
              确认执行
            </button>
            <button type="button" className={buttonClass} onClick={() => setPreview(null)}>返回</button>
          </div>
        </Card>
      )}
      {(error || message) && <p role="status">{error || message}</p>}
    </section>
  )
}
