import { ChangeDelivery } from './ChangeDelivery'
import { Diff } from './WorkspaceDiff'
import { useEffect, useMemo, useRef, useState } from 'react'
import type { ChangeDiff, ChangePage, RestoreItem, RestoreOperation, WorkspaceChange } from '../../api/changes'
import { isEvidencePinned } from '../../state/inspector'
import type { InspectorBodyProps } from './InspectorBodyProps'
import { EvidenceSourceBar, formatReadSummary, handleEvidenceRefreshKeyDown, idEntries, shortId } from './EvidenceSourceBar'
import { selectorParams } from './TaskArtifactsInspector'
import { buttonClass } from '../management/styles'
import { formatTimestamp } from '../lib/labels'

const statusLabels: Record<string, string> = {
  ready: '可撤销', conflict: '存在后续修改', busy: '工作区忙碌', unsupported: '仅记录',
  unavailable: '恢复材料不可用', deferred: '待预览检查', already_target: '目标内容已存在', prepared: '已保存意图',
  applied: '已恢复', target_reached: '目标已达到', pending: '待执行', not_executed: '未执行',
  needs_reconciliation: '需要核对', completed: '恢复完成', blocked: '未写入', partially_applied: '部分恢复',
  previewed: '撤销预览', applying: '执行中',
}
const label = (value: string) => statusLabels[value] ?? value
const operations: Record<string, string> = {
  create: '新建', patch: '局部修改', replace: '替换', delete: '删除', move: '移动', rename: '重命名', restore: '恢复',
}
const commandId = () => `cmd_${crypto.randomUUID().replaceAll('-', '')}`
const short = (hash: string | null) => hash?.slice(0, 10) ?? '不存在'

function taskOwnerKey(items: WorkspaceChange[]): string {
  return [...new Set(items.map(row => row.task_run_id).filter(Boolean))].sort().join(',')
}

function groupChanges(rows: WorkspaceChange[]) {
  const ordered = [...rows].sort((a, b) => a.workspace_sequence - b.workspace_sequence)
  const groups = new Map<string, WorkspaceChange[]>()
  const openChainKeyByPath = new Map<string, string>()
  const seenPaths = new Set<string>()
  const gapPaths = new Set<string>()
  for (const row of ordered) {
    const structural = Boolean(
      row.destination_path ||
      row.operation === 'delete' ||
      (row.origin === 'restore' && row.source_parent_identity),
    )
    if (structural) {
      if (seenPaths.has(row.path)) gapPaths.add(row.path)
      if (row.destination_path && seenPaths.has(row.destination_path)) gapPaths.add(row.destination_path)
      groups.set(`change:${row.change_id}`, [row])
      openChainKeyByPath.delete(row.path)
      if (row.destination_path) openChainKeyByPath.delete(row.destination_path)
      seenPaths.add(row.path)
      if (row.destination_path) seenPaths.add(row.destination_path)
      continue
    }
    const existingKey = openChainKeyByPath.get(row.path)
    const existingChain = existingKey ? groups.get(existingKey) : undefined
    const prev = existingChain?.at(-1)
    const continuous = Boolean(
      prev &&
      prev.task_run_id === row.task_run_id &&
      prev.coverage === 'complete' &&
      row.coverage === 'complete' &&
      prev.effect_state === 'applied' &&
      row.effect_state === 'applied' &&
      prev.after.exists === row.before.exists &&
      prev.after.sha256 === row.before.sha256 &&
      prev.after.byte_size === row.before.byte_size &&
      prev.after.mode === row.before.mode,
    )
    if (existingKey && existingChain && continuous) {
      existingChain.push(row)
    } else {
      if (seenPaths.has(row.path)) gapPaths.add(row.path)
      const nextKey = `chain:${row.change_id}`
      groups.set(nextKey, [row])
      openChainKeyByPath.set(row.path, nextKey)
    }
    seenPaths.add(row.path)
  }
  return { groups, gapPaths }
}

function countDiffLines(diffText: string): { added: number; removed: number } | null {
  let remainingBefore = 0
  let remainingAfter = 0
  let seenHunk = false
  let added = 0
  let removed = 0
  for (const line of diffText.replace(/\n$/, '').split('\n')) {
    const hunk = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/.exec(line)
    if (hunk) {
      seenHunk = true
      remainingBefore = Number(hunk[2] ?? 1)
      remainingAfter = Number(hunk[4] ?? 1)
      continue
    }
    if (line.startsWith('\\ ')) continue
    if (remainingBefore > 0 || remainingAfter > 0) {
      if (line[0] === '-' && remainingBefore > 0) {
        remainingBefore -= 1
        removed += 1
      } else if (line[0] === '+' && remainingAfter > 0) {
        remainingAfter -= 1
        added += 1
      } else if (line[0] === ' ' && remainingBefore > 0 && remainingAfter > 0) {
        remainingBefore -= 1
        remainingAfter -= 1
      }
    }
  }
  return seenHunk ? { added, removed } : null
}

function formatLineDelta(chain: WorkspaceChange[], currentDiff: ChangeDiff | null): string {
  const first = chain[0]
  const row = chain.at(-1)!
  const matchesSingle =
    chain.length === 1 &&
    currentDiff?.change?.change_id === row.change_id &&
    (!currentDiff.chain_ids?.length ||
      (currentDiff.chain_ids.length === 1 && currentDiff.chain_ids[0] === row.change_id))
  const matchesChain =
    chain.length > 1 &&
    Boolean(
      currentDiff?.chain_ids &&
      currentDiff.chain_ids.length === chain.length &&
      chain.every((item, index) => currentDiff.chain_ids![index] === item.change_id),
    )
  if (currentDiff && (matchesSingle || matchesChain)) {
    if (!currentDiff.complete || currentDiff.next_offset !== null) return '行数未统计'
    if (chain.some(item => item.coverage !== 'complete')) return '行数未统计'
    if (row.destination_path) {
      return first.before.sha256 === row.after.sha256 ? '+0 −0' : '行数未统计'
    }
    const counts = typeof currentDiff.diff === 'string' ? countDiffLines(currentDiff.diff) : null
    if (counts) return `+${counts.added} −${counts.removed}`
    if (first.before.exists === row.after.exists && first.before.sha256 === row.after.sha256) {
      return '+0 −0'
    }
    return '行数未统计'
  }
  if (chain.length > 1) return '行数未统计'
  if (row.coverage !== 'complete' || row.added_lines == null || row.removed_lines == null) {
    return '行数未统计'
  }
  if (
    row.added_lines === 0 &&
    row.removed_lines === 0 &&
    (row.before.exists !== row.after.exists || row.before.sha256 !== row.after.sha256)
  ) {
    return '行数未统计'
  }
  return `+${row.added_lines} −${row.removed_lines}`
}

function previewTitle(operation: RestoreOperation): string {
  if (operation.items.length === 1) {
    const first = operation.items[0]
    if (first.destination_path) return `将恢复 ${first.path} → ${first.destination_path}`
    if (first.hunk_ids?.length) return `将撤销 ${first.path} 所选 ${first.hunk_ids.length} 个修改块`
    if (!first.desired.exists) return `将移除 ${first.path} 的新建内容`
    if (!first.expected.exists) return `将重建 ${first.path} 的修改前内容`
    return `将恢复 ${first.path} 的内容`
  }
  return `将恢复 ${operation.items.length} 个文件的内容`
}

function isExpiryRisk(row: WorkspaceChange): boolean {
  if (row.restore_support === 'unavailable') return true
  const detail = `${row.restore_reason ?? ''} ${row.omission_reason ?? ''}`
  return /过期|已清理|到期|expired|retention/i.test(detail)
}

function isBlockedRestoreItem(item: RestoreItem): boolean {
  return Boolean(item.preview_unavailable || !['pending', 'target_reached'].includes(item.state))
}

function matchesHistoricalDiff(item: RestoreItem, currentDiff: ChangeDiff | null): boolean {
  if (
    !currentDiff ||
    !currentDiff.complete ||
    currentDiff.next_offset !== null ||
    !currentDiff.diff ||
    !currentDiff.change ||
    item.destination_path ||
    currentDiff.change.destination_path ||
    currentDiff.change.path !== item.path
  ) {
    return false
  }
  const diffIds = currentDiff.chain_ids?.length ? currentDiff.chain_ids : [currentDiff.change.change_id]
  if (diffIds.length !== item.change_ids.length || !diffIds.every((id, index) => id === item.change_ids[index])) {
    return false
  }
  const diffBefore = currentDiff.before ?? currentDiff.change.before
  const diffAfter = currentDiff.after ?? currentDiff.change.after
  return (
    diffAfter.exists === item.expected.exists &&
    diffAfter.sha256 === item.expected.sha256 &&
    diffAfter.mode === item.expected.mode &&
    diffBefore.exists === item.desired.exists &&
    diffBefore.sha256 === item.desired.sha256 &&
    diffBefore.mode === item.desired.mode
  )
}

function RestoreItemView({item, completed, defaultSplit, currentDiff}: {item: RestoreItem; completed: boolean; defaultSplit: boolean; currentDiff: ChangeDiff | null}) {
  const hasHunks = !!item.hunk_ids?.length
  const localName = (path: string, name: string) => [...path.split('/').slice(0, -1), name].join('/')
  const direction = item.destination_path
    ? `恢复方向：将当前路径文件移回修改前路径`
    : hasHunks
      ? `恢复方向：基于当前磁盘内容仅撤销所选 ${item.hunk_ids!.length} 个修改块`
      : !item.desired.exists
        ? `恢复方向：移除本次新建文件（修改前不存在）`
        : !item.expected.exists
          ? `恢复方向：从修改前快照重建此文件（当前不存在）`
          : `恢复方向：将此文件恢复为修改前的内容`
  const modeChanged = item.expected.mode !== item.desired.mode
  const verifiedHistory = !completed && !hasHunks && !item.preview_diff && !isBlockedRestoreItem(item) && matchesHistoricalDiff(item, currentDiff)
  const historyCounts = verifiedHistory && currentDiff ? countDiffLines(currentDiff.diff) : null
  return <li className="min-w-0 space-y-1.5 break-all">
    <div className="flex flex-wrap items-baseline justify-between gap-2">
      <strong>{item.path}{item.destination_path && ` → ${item.destination_path}`}</strong>
      <span className="text-secondary">{label(item.state)}</span>
    </div>
    <p className="text-secondary">{direction}</p>
    {!completed && !hasHunks && !item.preview_diff && !isBlockedRestoreItem(item) && (
      verifiedHistory ? (
        <p className="text-secondary">
          已核对路径与版本：将按对应历史变更反向恢复{historyCounts ? `（原历史 +${historyCounts.added} −${historyCounts.removed}）` : ''}，无逐行恢复预览。
        </p>
      ) : (
        <p className="text-secondary">缺少逐行恢复预览（确认后将按此路径与修改前快照直接恢复；版本哈希见下方详情）。</p>
      )
    )}
    {modeChanged && (
      <p>权限变化：{item.expected.mode?.toString(8) ?? '无'} → {item.desired.mode?.toString(8) ?? '无'}</p>
    )}
    {item.reason && <p className={item.state === 'conflict' ? 'text-failed' : undefined}>{item.reason}</p>}
    {item.preview_unavailable && <p role="status" className="text-failed">当前文件或预览已变化，请重新预览。</p>}
    {!completed && item.preview_diff && <Diff value={item.preview_diff} preview defaultSplit={defaultSplit}/>}
    {item.preview_truncated && <p role="status" className="text-secondary">预览已达到显示上限，仅展示部分差异。</p>}
    <details className="text-secondary">
      <summary className="cursor-pointer">版本与权限详情</summary>
      <p className="mt-1">当前 {hasHunks ? 'C' : 'B'} {short(item.expected.sha256)} → 恢复 {hasHunks ? 'D' : 'A'} {short(item.desired.sha256)}</p>
      <p>权限 {item.expected.mode?.toString(8) ?? '无'} → {item.desired.mode?.toString(8) ?? '无'}</p>
    </details>
    {completed && ['applied', 'needs_reconciliation'].includes(item.state) && <details className="text-secondary">
      <summary className="cursor-pointer">保全材料</summary>
      <p className="mt-1">保全位置：{localName(item.path, item.capture_name)}</p>
      {item.state === 'needs_reconciliation' && <p>可能的临时位置：{localName(item.destination_path ?? item.path, item.temporary_name)}</p>}
    </details>}
  </li>
}

type PreviewSelection = {command_id: string; change_ids: string[]; hunk_ids?: string[]; versions?: Record<string, number>}
type PreviewArgs = [string[], string[] | undefined, Record<string, number> | undefined]

export function ChangesInspector(props: InspectorBodyProps) {
  const { client, workspaceId, sessionId } = props
  if (!client || !workspaceId || !sessionId) return <p className="p-4">选择会话后查看代码变更。</p>
  return <ChangesBody key={JSON.stringify([workspaceId, sessionId, props.target?.taskRunId, props.target?.workflowRunId, props.target?.nodeRunId, props.currentTaskRunId])} {...props} client={client} workspaceId={workspaceId} sessionId={sessionId} />
}

function ChangesBody({client, workspaceId, sessionId, active, target, currentTaskRunId, connection, syncStore, onOpenFile, fileBuffers, inspectorStore, evidenceVersion, evidenceEpoch}: InspectorBodyProps & {client: NonNullable<InspectorBodyProps['client']>; workspaceId: string; sessionId: string}) {
  const params = useMemo(() => selectorParams(target, currentTaskRunId), [target, currentTaskRunId])
  const pinned = isEvidencePinned(target)
  const [page, setPage] = useState<ChangePage | null>(null)
  const loadedPage = useRef<ChangePage | null>(null)
  const loadedPageCount = useRef(1)
  const [selection, setSelection] = useState<Record<string, number>>({})
  const selected = Object.keys(selection)
  const selectionRef = useRef(selection)
  selectionRef.current = selection
  const [selectedHunks, setSelectedHunks] = useState<string[]>([])
  const [focused, setFocused] = useState<string | null>(null)
  const [diff, setDiff] = useState<ChangeDiff | null>(null)
  const [diffLoading, setDiffLoading] = useState(false)
  const [diffError, setDiffError] = useState<string | null>(null)
  const [userCollapsed, setUserCollapsed] = useState(false)
  const [moreOpen, setMoreOpen] = useState(false)
  const [hunkPickerOpen, setHunkPickerOpen] = useState(false)
  const [, setExpiryTick] = useState(0)
  const autoExpandedViewRef = useRef<string | null>(null)
  const [operation, setOperation] = useState<RestoreOperation | null>(null)
  const operationRef = useRef(operation)
  operationRef.current = operation
  const [unverified, setUnverified] = useState<string | null>(null)
  const [receipt, setReceipt] = useState<RestoreOperation | null>(null)
  const [previewing, setPreviewing] = useState<'files' | 'hunks' | null>(null)
  const [pending, setPending] = useState(false)
  const [meta, setMeta] = useState<{ loading: boolean; listError: string | null; stale: boolean; conflict: string | null; at: number | null }>({
    loading: false, listError: null, stale: false, conflict: null, at: null,
  })
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [timeline, setTimeline] = useState(false)
  const [layout, setLayout] = useState<'compact' | 'roomy' | 'wide'>('compact')
  const previewHeading = useRef<HTMLHeadingElement>(null)
  const diffHeading = useRef<HTMLHeadingElement>(null)
  const listRowRefs = useRef(new Map<string, HTMLElement>())
  const selectionGeneration = useRef(0)
  const panelRef = useRef<HTMLElement>(null)
  const mounted = useRef(true)
  const gate = useRef(false)
  const generation = useRef(0)
  const diffGeneration = useRef(0)
  const applyKey = useRef<string | null>(null)
  const retryPreview = useRef<PreviewSelection | null>(null)
  const lastPreviewArgs = useRef<PreviewArgs | null>(null)
  const prevEpochRef = useRef(evidenceEpoch)
  const prevVersionRef = useRef(evidenceVersion)
  const invalidatePreview = () => {
    selectionGeneration.current += 1
    setOperation(null)
    retryPreview.current = null
  }
  const storageKey = `morrow.restore.v1.${workspaceId}.${sessionId}`
  useEffect(() => { mounted.current = true; return () => { mounted.current = false } }, [])
  useEffect(() => {
    if (!panelRef.current || typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(([entry]) => {
      const width = entry.contentRect.width
      // A wide panel leaves at least 632px for the diff after the file list and gap.
      setLayout(width >= 840 ? 'wide' : width >= 600 ? 'roomy' : 'compact')
    })
    observer.observe(panelRef.current)
    return () => observer.disconnect()
  }, [])

  const refresh = async (append = false, reviewedVersions: Record<string, number> = {}, forceSwitch = false) => {
    const previous = loadedPage.current
    if (append && !previous?.next_cursor) return
    const version = ++generation.current
    setMeta(m => ({ ...m, loading: true }))
    try {
      const load = (cursor?: string | null) => client.workspaceChanges(workspaceId, sessionId, {...params, ...(cursor ? {cursor} : {})})
      let result = await load(append ? previous?.next_cursor : null)
      const items = append ? [...previous!.items, ...result.items] : [...result.items]
      let count = append ? loadedPageCount.current + 1 : 1
      while (!append && result.next_cursor && count < loadedPageCount.current) {
        if (!mounted.current || version !== generation.current) return
        result = await load(result.next_cursor)
        items.push(...result.items)
        count += 1
      }
      if (mounted.current && version === generation.current) {
        const next = {...result, items}
        const prevOwner = previous ? taskOwnerKey(previous.items) : ''
        const nextOwner = taskOwnerKey(items)
        const hasInteractiveWork = Object.keys(selectionRef.current).length > 0 || operationRef.current !== null
        if (!forceSwitch && !append && !pinned && previous && prevOwner && nextOwner && prevOwner !== nextOwner && hasInteractiveWork) {
          setMeta(m => ({ ...m, listError: null, stale: true, conflict: '已有新结果；已保留当前预览与选区，可查看最新任务。' }))
          return
        }
        const versions = new Map(items.map(row => [row.change_id, row.row_version]))
        if (previous && (items.length !== previous.items.length || previous.items.some(
          row => versions.has(row.change_id) ? versions.get(row.change_id) !== row.row_version : true
        ))) {
          invalidatePreview()
          if (!append && (count < loadedPageCount.current || previous.items.some(row => !versions.has(row.change_id)))) {
            setNotice('修改列表已更新；保留仍可核对的选区。')
          }
        }
        loadedPage.current = next
        loadedPageCount.current = count
        setPage(next)
        setMeta({ loading: false, listError: null, stale: false, conflict: null, at: Date.now() })
        setSelection(previous => Object.fromEntries(Object.entries(previous).flatMap(([id, rowVersion]) => {
          const expected = reviewedVersions[id] ?? rowVersion
          return versions.get(id) === expected ? [[id, expected]] : []
        })))
        setError(null)
      }
    } catch (e) {
      if (mounted.current && version === generation.current) {
        const message = (e as Error).message
        setMeta(m => ({ ...m, listError: message }))
        setError(message)
      }
    } finally {
      if (mounted.current && version === generation.current) setMeta(m => ({ ...m, loading: false }))
    }
  }
  useEffect(() => {
    if (active) void refresh()
    else {
      invalidatePreview()
      if (loadedPage.current) setMeta(m => ({ ...m, stale: true }))
    }
    return () => { selectionGeneration.current += 1 }
  }, [active, connection])
  useEffect(() => {
    if (prevVersionRef.current === evidenceVersion) return
    prevVersionRef.current = evidenceVersion
    if (active && !gate.current) void refresh()
    else if (loadedPage.current) setMeta(m => ({ ...m, stale: true }))
  }, [active, evidenceVersion])
  const resetLocalState = () => {
    generation.current += 1
    diffGeneration.current += 1
    loadedPage.current = null
    setPage(null)
    setSelection({})
    setSelectedHunks([])
    setFocused(null)
    setDiff(null)
    setDiffLoading(false)
    setDiffError(null)
    setUserCollapsed(false)
    setMoreOpen(false)
    setHunkPickerOpen(false)
    autoExpandedViewRef.current = null
    setReceipt(null)
    lastPreviewArgs.current = null
    setMeta(m => ({ ...m, conflict: null, listError: null, stale: false }))
    setNotice(null)
    setError(null)
    invalidatePreview()
  }
  useEffect(() => {
    if (prevEpochRef.current === evidenceEpoch) return
    prevEpochRef.current = evidenceEpoch
    resetLocalState()
    if (active) void refresh(false, {}, true)
  }, [active, evidenceEpoch])
  useEffect(() => {
    if (!syncStore || !active) return
    let cursor = syncStore.getState().cursor
    return syncStore.subscribe(() => {
      if (cursor !== syncStore.getState().cursor) { cursor = syncStore.getState().cursor; if (!gate.current) void refresh() }
    })
  }, [syncStore, active])
  useEffect(() => {
    if (!active || !operation) return
    previewHeading.current?.focus()
    previewHeading.current?.scrollIntoView?.({block: 'nearest'})
  }, [active, operation])

  const showDiff = async (
    row: WorkspaceChange,
    append = false,
    chainIds: string[] = [row.change_id],
    options: { focusHeading?: boolean } = {},
  ) => {
    const version = ++diffGeneration.current
    setUserCollapsed(false)
    setFocused(row.change_id)
    setDiffLoading(true)
    setDiffError(null)
    if (!append) {
      setDiff(null)
      setHunkPickerOpen(false)
      if (selectedHunks.length) { setSelectedHunks([]); invalidatePreview() }
    }
    try {
      const value = await client.workspaceChangeDiff(workspaceId, sessionId, row.change_id, {...params, chain: (append ? diff?.chain_ids ?? chainIds : chainIds).join(','), ...(append && diff?.next_offset !== null ? {offset: diff?.next_offset} : {})})
      if (mounted.current && version === diffGeneration.current) {
        setDiff(previous => append && previous ? {...value, hunks: previous.hunks, hunk_reason: previous.hunk_reason, diff: previous.diff + value.diff} : value)
        if (options.focusHeading) {
          requestAnimationFrame(() => diffHeading.current?.focus())
        }
      }
    } catch (e) {
      if (mounted.current && version === diffGeneration.current) setDiffError((e as Error).message)
    } finally {
      if (mounted.current && version === diffGeneration.current) setDiffLoading(false)
    }
  }

  const act = async (work: () => Promise<void>) => {
    if (gate.current) return
    gate.current = true; setPending(true); setError(null)
    try { await work() } catch (e) { if (mounted.current) setError((e as Error).message) }
    finally { gate.current = false; if (mounted.current) setPending(false) }
  }
  const rememberSubmission = (op: RestoreOperation, key: string) => {
    try { sessionStorage.setItem(storageKey, JSON.stringify({operation_id: op.operation_id, command_id: key, submitted: true})) }
    catch { setNotice('浏览器无法保存恢复回执，请保留操作 ID。') }
  }
  const notifyRestored = (result: RestoreOperation) => {
    const paths = result.items.flatMap(item =>
      ['applied','target_reached','needs_reconciliation'].includes(item.state)
        ? [item.path, ...(item.destination_path ? [item.destination_path] : [])] : [])
    if (paths.length) {
      setNotice('原任务结果、审阅和测试记录仍属于历史版本，请重新验证。')
      for (const path of paths) if (fileBuffers) void fileBuffers.load({workspaceId, sessionId}, path)
      window.dispatchEvent(new CustomEvent('morrow:workspace-restored', {detail: {workspaceId, sessionId, paths}}))
    }
  }
  const statusGeneration = useRef(0)
  const status = async (id = receipt?.operation_id ?? operation?.operation_id) => {
    if (!id) return
    const generation = ++statusGeneration.current
    const value = await client.restoreStatus(workspaceId, sessionId, id)
    if (!mounted.current || generation !== statusGeneration.current) return
    if (value.operation_id !== id) throw new Error('恢复操作编号不一致')
    setUnverified(null)
    if (unverified === id) setError(null)
    if (value.state === 'previewed') {
      setNotice('原操作仍为预览状态，尚无写入结果。')
      return
    }
    if (receipt?.operation_id !== id || receipt.state !== value.state) notifyRestored(value)
    setReceipt(value)
    setOperation(previous => previous?.operation_id === id ? null : previous)
    await refresh()
  }
  useEffect(() => {
    try {
      const saved = JSON.parse(sessionStorage.getItem(storageKey) ?? 'null') as {operation_id: string; submitted?: boolean} | null
      if (saved?.operation_id) {
        setUnverified(saved.operation_id)
        void status(saved.operation_id).catch(e => { if (mounted.current) setError((e as Error).message) })
      }
    } catch { /* Invalid browser state cannot authorize a write. */ }
  }, [])
  useEffect(() => {
    const check = () => { if (active && !gate.current) {
      if (unverified || receipt) void status(unverified ?? receipt?.operation_id).catch(e => { if (mounted.current) setError((e as Error).message) })
      else void refresh()
    } }
    window.addEventListener('online', check); window.addEventListener('focus', check)
    return () => { window.removeEventListener('online', check); window.removeEventListener('focus', check) }
  }, [receipt, active, unverified])

  const rows = page?.items ?? []
  const taskIds = [...new Set(rows.map(r => r.task_run_id).filter(Boolean))]
  const scope = page?.scope
  const selectorMismatch = scope ? Boolean(
    (params.task_run_id && scope.task_run_id !== params.task_run_id) ||
    (params.workflow_run_id && !scope.workflow_run_ids.includes(params.workflow_run_id)) ||
    (params.node_run_id && !scope.node_run_ids.includes(params.node_run_id)) ||
    rows.some(row => !scope.task_ids.includes(row.task_run_id))
  ) : Boolean(params.task_run_id && rows.some(r => r.task_run_id !== params.task_run_id))
  const scopeVerified = page !== null && !meta.listError && !selectorMismatch && !meta.conflict
  const writeBlocked = !scopeVerified || pending || meta.loading || Boolean(unverified)

  const { groups, gapPaths } = useMemo(() => groupChanges(rows), [rows])
  const groupEntries = useMemo(() => [...groups], [groups])
  const isSingleFileView = !timeline && groupEntries.length === 1 && !page?.next_cursor

  useEffect(() => {
    if (!active || !scopeVerified || !isSingleFileView || userCollapsed || focused || diff || diffLoading || diffError || meta.loading) {
      return
    }
    const chain = groupEntries[0][1]
    const targetRow = chain.at(-1)!
    const viewKey = `${page.view_digest}:${chain.map(r => r.change_id).join(',')}`
    if (autoExpandedViewRef.current === viewKey) return
    autoExpandedViewRef.current = viewKey
    void showDiff(targetRow, false, chain.map(item => item.change_id), { focusHeading: false })
  }, [active, scopeVerified, page, isSingleFileView, userCollapsed, focused, diff, diffLoading, diffError, meta.loading, groupEntries])

  const fullIds = idEntries([
    ['范围模式', pinned ? (params.node_run_id ? '固定在此节点' : params.workflow_run_id ? '固定在此工作流' : '固定在此任务') : '跟随最新证据'],
    ['目标名称', target?.label],
    ['节点 ID', params.node_run_id],
    ['工作流 ID', params.workflow_run_id],
    ['任务 ID', params.task_run_id ?? (taskIds.length === 1 ? taskIds[0] : null)],
    ['涉及任务', !params.task_run_id && taskIds.length > 1 ? taskIds.join('、') : null],
  ])

  const pinnedSummary = params.node_run_id
    ? `已固定 · 节点 ${shortId(params.node_run_id)}`
    : params.workflow_run_id
      ? `已固定 · 工作流 ${shortId(params.workflow_run_id)}`
      : params.task_run_id
        ? `已固定 · 任务 ${shortId(params.task_run_id)}`
        : '已固定'
  const sourceMode = pinned
    ? pinnedSummary
    : !page || meta.listError || selectorMismatch
      ? '范围待核对'
      : taskIds.length > 1
        ? `多任务（${taskIds.length} 项）`
        : '本次任务'
  const sourceScope = !page || meta.listError || selectorMismatch
    ? (pinned ? '范围待核对' : null)
    : taskIds.length > 1 && pinned
      ? `多任务（${taskIds.length} 项）`
      : rows.length === 0
        ? '无变更'
        : null

  const verificationText = selectorMismatch
    ? '归属不一致'
    : meta.listError
      ? (pinned ? '目标不可用' : '核对失败')
      : meta.stale
        ? '待更新'
        : page
          ? '已核对'
          : '核对中'
  const readSummary = formatReadSummary(meta.loading, meta.listError, meta.stale, Boolean(page), meta.at)
  const reviewSummaryStatus = page && rows.length > 0
    ? (rows.every(r => r.review_state === 'reviewed') ? '已审阅' : '待审阅')
    : null

  const returnToLatest = () => {
    resetLocalState()
    if (inspectorStore) inspectorStore.clearEvidenceTargets()
    else void refresh(false, {}, true)
  }

  const toggle = (ids: string[], enabled: boolean) => {
    setSelection(old => enabled ? {...old, ...Object.fromEntries(rows.filter(row => ids.includes(row.change_id)).map(row => [row.change_id, row.row_version]))}
      : Object.fromEntries(Object.entries(old).filter(([id]) => !ids.includes(id))))
    invalidatePreview()
  }
  const toggleHunk = (id: string, checked: boolean) => {
    setSelectedHunks(old => checked ? [...old, id] : old.filter(value => value !== id))
    invalidatePreview()
  }
  const preview = (changeIds: string[], hunkIds?: string[], versions?: Record<string, number>) => {
    lastPreviewArgs.current = [changeIds, hunkIds, versions]
    return act(async () => {
      const desired = {change_ids: changeIds, ...(hunkIds?.length ? {hunk_ids: hunkIds} : {}), ...(versions ? {versions} : {})}
      const prior = retryPreview.current
      const sameSelection = prior && JSON.stringify([prior.change_ids, prior.hunk_ids, prior.versions])
        === JSON.stringify([changeIds, hunkIds, versions])
      const request = sameSelection ? prior : {...desired, command_id: commandId()}
      retryPreview.current = request
      const version = ++selectionGeneration.current
      setOperation(null)
      setPreviewing(hunkIds?.length ? 'hunks' : 'files')
      try {
        const result = await client.previewRestore(workspaceId, sessionId, {...params, ...request})
        if (!mounted.current || version !== selectionGeneration.current) return
        applyKey.current = commandId()
        setOperation(result)
        retryPreview.current = null
      } catch (e) {
        if (mounted.current && version === selectionGeneration.current) throw e
      } finally {
        if (mounted.current) setPreviewing(null)
      }
    })
  }
  const apply = () => act(async () => {
    if (!operation || !applyKey.current || !scopeVerified || scopeMismatch) return
    const currentExpires = Date.parse(operation.expires_at)
    if (!Number.isFinite(currentExpires) || currentExpires <= Date.now()) {
      setError('预览已过期，请重新预览。')
      return
    }
    if (operation.items.length === 0 || operation.items.some(isBlockedRestoreItem)) {
      setError('存在冲突或不可用项，当前预览不可写入，请取消或重新预览。')
      return
    }
    statusGeneration.current++
    rememberSubmission(operation, applyKey.current)
    setReceipt(null)
    setUnverified(operation.operation_id)
    const result = await client.applyRestore(workspaceId, sessionId, {preview_id: operation.operation_id, preview_digest: operation.preview_digest, command_id: applyKey.current})
    if (!mounted.current) return
    if (result.operation_id !== operation.operation_id) throw new Error('恢复操作编号不一致')
    setUnverified(null)
    setReceipt(result)
    invalidatePreview()
    notifyRestored(result)
    setSelection({}); setSelectedHunks([]); setDiff(null); setFocused(null); await refresh()
  })
  const reviewIds = (ids: string[], explicitVersions?: Record<string, number>) => act(async () => {
    const versionsToSend = explicitVersions ?? Object.fromEntries(
      rows.filter(r => ids.includes(r.change_id)).map(r => [r.change_id, selection[r.change_id] ?? r.row_version]),
    )
    const result = await client.reviewChanges(workspaceId, sessionId, {...params, command_id: commandId(), change_ids: ids, versions: versionsToSend})
    if (!mounted.current) return
    invalidatePreview()
    const versions = result.versions ?? {}
    const previousPage = loadedPage.current
    if (previousPage) {
      const reviewed = {
        ...previousPage,
        items: previousPage.items.map(row => (versions[row.change_id] !== undefined || ids.includes(row.change_id))
          ? {...row, review_state: 'reviewed' as const, ...(versions[row.change_id] !== undefined ? {row_version: versions[row.change_id]} : {})}
          : row),
      }
      loadedPage.current = reviewed
      setPage(reviewed)
    }
    setSelection(previous => Object.fromEntries(Object.entries(previous).map(
      ([id, version]) => [id, versions[id] ?? version],
    )))
    await refresh(false, versions)
  })
  const pinSnapshots = (ids: string[]) => act(async () => {
    await client.pinChangeSnapshots(workspaceId, sessionId, {...params, command_id: commandId(), change_ids: ids})
    if (mounted.current) setNotice('所选恢复快照已固定保留。')
    await refresh()
  })

  const focusedRow = rows.find(row => row.change_id === focused)
  const focusedGroup = focusedRow ? groupEntries.find(([, chain]) => chain.some(r => r.change_id === focusedRow.change_id)) : undefined
  const focusedChain = focusedGroup?.[1] ?? (focusedRow ? [focusedRow] : [])
  const focusedActionIds = timeline && focusedRow ? [focusedRow.change_id] : focusedChain.map(r => r.change_id)
  const focusedActionVersions = Object.fromEntries(
    rows.filter(r => focusedActionIds.includes(r.change_id)).map(r => [r.change_id, r.row_version]),
  )
  const focusedHasUnreviewed = rows.some(r => focusedActionIds.includes(r.change_id) && r.review_state !== 'reviewed')

  const selectedRows = rows.filter(r => selected.includes(r.change_id))
  const selectedFileCount = new Set(selectedRows.map(r => r.path)).size
  const allSelectedReviewed = selectedRows.length > 0 && selectedRows.every(r => r.review_state === 'reviewed')
  const loadedFileCount = new Set(rows.map(row => row.path)).size
  const reviewedCount = rows.filter(r => r.review_state === 'reviewed').length
  const hasExpiryRisk = rows.some(isExpiryRisk)

  const shownOperation = operation ?? receipt
  const completed = !!shownOperation && shownOperation.state !== 'previewed'
  const expiresAtMs = shownOperation ? Date.parse(shownOperation.expires_at) : NaN
  const previewExpired = Boolean(shownOperation && !completed && (!Number.isFinite(expiresAtMs) || expiresAtMs <= Date.now()))
  const hasPreviewConflict = Boolean(shownOperation && !completed && (shownOperation.items.length === 0 || shownOperation.items.some(isBlockedRestoreItem)))
  const owner = shownOperation?.selectors
  const scopeMismatch = !!owner && ['task_run_id', 'workflow_run_id', 'node_run_id'].some(key =>
    (owner[key as keyof typeof owner] ?? null) !== (params[key as keyof typeof params] ?? null))
  const canRedo = completed && !scopeMismatch && shownOperation.state !== 'needs_reconciliation'
  const confirmCount = shownOperation?.items.length ?? 0
  useEffect(() => {
    if (!operation || operation.state !== 'previewed') return
    const ms = Date.parse(operation.expires_at)
    if (!Number.isFinite(ms)) return
    const delay = ms - Date.now()
    if (delay <= 0 || delay > 2_147_483_647) return
    const timer = window.setTimeout(() => setExpiryTick(value => value + 1), delay + 25)
    return () => window.clearTimeout(timer)
  }, [operation])

  const shownReceipt = shownOperation && <section className="my-3 rounded-lg border border-subtle bg-raised p-3" aria-label="恢复预览与结果">
    <h3 ref={operation ? previewHeading : undefined} tabIndex={-1} className="text-sm font-medium" role="status">
      {completed ? label(shownOperation.state) : previewTitle(shownOperation)}
    </h3>
    {completed && <p className="mt-1 break-words text-xs text-secondary">
      操作归属：{owner?.node_run_id ? '节点' : owner?.workflow_run_id ? '工作流' : '任务'} {owner?.node_run_id ?? owner?.workflow_run_id ?? owner?.task_run_id ?? shownOperation.task_run_ids?.join('、') ?? '原会话选区'}
      {scopeMismatch && ' · 其他选区'}
    </p>}
    {completed && ['partially_applied', 'blocked', 'needs_reconciliation'].includes(shownOperation.state) && (
      <p role="alert" className="mt-1 text-xs text-failed">
        {shownOperation.state === 'partially_applied'
          ? '部分恢复：仅部分文件完成写入，请核对下方各项状态后再决定后续操作。'
          : shownOperation.state === 'needs_reconciliation'
            ? '恢复结果尚待核对：请先点击「核对中断结果」确认磁盘实际状态。'
            : '本次恢复未写入文件，请先处理冲突或重新预览。'}
      </p>
    )}
    <ul className="mt-2 space-y-2 text-xs">{shownOperation.items.map(item =>
      <RestoreItemView key={item.path} item={item} completed={completed} defaultSplit={layout !== 'compact'} currentDiff={diff}/>
    )}</ul>
    {!completed && (
      previewExpired
        ? <p role="alert" className="mt-2 text-xs text-failed">预览已过期（有效期至 {Number.isFinite(expiresAtMs) ? formatTimestamp(shownOperation.expires_at) : '未知'}），请重新生成预览。</p>
        : hasPreviewConflict
          ? <p role="alert" className="mt-2 text-xs text-failed">存在冲突或不可用项：不可执行部分写入，请取消或修复后重新预览。</p>
          : <p className="mt-2 text-xs text-secondary">有效期至 {formatTimestamp(shownOperation.expires_at)}；执行前会再次核对文件。仅改写上述工作区文件，Git 暂存区与提交历史不受影响。</p>
    )}
    <details className="mt-2 break-all text-xs text-secondary">
      <summary className="cursor-pointer">操作凭据</summary>
      <p className="mt-1 font-mono">{shownOperation.operation_id}</p>
    </details>
    <div className="mt-3 flex flex-wrap gap-2">
      {!completed && (
        <>
          <button type="button" className={`${buttonClass} approval-primary-action`} disabled={writeBlocked || previewExpired || hasPreviewConflict || scopeMismatch} onClick={() => void apply()}>
            确认恢复 {confirmCount} 个文件
          </button>
          <button type="button" className={buttonClass} disabled={pending} onClick={() => invalidatePreview()}>
            取消
          </button>
          {(previewExpired || hasPreviewConflict) && lastPreviewArgs.current && (
            <button type="button" className={buttonClass} disabled={writeBlocked} onClick={() => void preview(...lastPreviewArgs.current!)}>
              重新预览
            </button>
          )}
        </>
      )}
      {completed && <button type="button" className={buttonClass} disabled={pending} onClick={() => void act(() => status(shownOperation.operation_id))}>查询原操作状态</button>}
      {shownOperation.state === 'needs_reconciliation' && <button type="button" className={buttonClass} disabled={writeBlocked} onClick={() => void act(async () => {const result = await client.reconcileRestore(workspaceId, sessionId, shownOperation.operation_id, commandId()); if (mounted.current) {setReceipt(result); await refresh()}})}>核对中断结果</button>}
      {canRedo && shownOperation.items.some(i => i.change_id && ['applied','target_reached'].includes(i.state)) && <button type="button" className={buttonClass} disabled={writeBlocked} onClick={() => void preview(shownOperation.items.filter(i => ['applied','target_reached'].includes(i.state) && i.change_id).map(i => i.change_id!))}>预览恢复刚才撤销的内容</button>}
    </div>
  </section>

  const previewIndicator = <p role="status" className="my-2 text-xs text-secondary">正在生成恢复预览…</p>

  const singleRecordOnly = rows.length === 1 && !page?.next_cursor
  const showListPane = !isSingleFileView || userCollapsed
  const showDetailPane = layout === 'wide' || !showListPane || Boolean(focusedRow)
  const hideListOnMobileDetail = layout !== 'wide' && !isSingleFileView && Boolean(focusedRow)

  const returnToList = () => {
    const returnId = focusedRow?.change_id
    setFocused(null)
    setDiff(null)
    setDiffError(null)
    setMoreOpen(false)
    setHunkPickerOpen(false)
    if (isSingleFileView) setUserCollapsed(true)
    if (returnId) {
      requestAnimationFrame(() => listRowRefs.current.get(returnId)?.focus())
    }
  }

  const showBatchBar = !singleRecordOnly && selected.length > 0 && (!focusedRow || selectedFileCount > 1 || (timeline && selected.length > 1))
  const batchAlreadyVisible = showBatchBar
  const boundaryNote = [
    page?.coverage_message
      ? `${page.coverage_message}。普通快照保留 30 天，可手动固定；审阅仅表示已阅读；撤销保留 Git 暂存区与提交历史。`
      : '仅记录受控工具写入与后续恢复；普通快照保留 30 天，撤销保留 Git 暂存区与提交历史。',
    page?.observed_commands ? `其中 ${page.observed_commands} 条有声明范围的前后观察；范围外仍未覆盖。` : null,
  ].filter(Boolean).join(' ')
  const actionError = error && error !== meta.listError ? error : null

  return <section ref={panelRef} className="flex h-full min-h-0 min-w-0 flex-col overflow-hidden" aria-label="代码变更" data-inspector-kind="changes" onKeyDown={event => handleEvidenceRefreshKeyDown(event, () => void refresh())}>
    <EvidenceSourceBar
      compact
      mode={sourceMode}
      scope={sourceScope}
      ids={fullIds}
      status={reviewSummaryStatus}
      verification={verificationText}
      read={readSummary}
      boundaryNote={boundaryNote}
      stale={Boolean((meta.listError && page) || meta.stale)}
      pinned={pinned}
      hasError={Boolean(meta.listError || selectorMismatch)}
      conflict={meta.conflict}
      hasUpdate={Boolean(meta.conflict)}
      loading={pending || meta.loading}
      onLatest={inspectorStore || meta.conflict ? returnToLatest : undefined}
      onRefresh={() => void refresh()}
    />
    <div className="min-h-0 flex-1 overflow-y-auto p-3">
      {!!page?.uncovered_commands && <p role="status" className="mb-2 text-xs text-secondary">另有 {page.uncovered_commands} 条命令的文件影响未完整捕获。</p>}
      {page?.empty_message && <p className="mb-2 text-xs">{page.empty_message}</p>}
      {selectorMismatch && <p role="alert" className="mb-2 text-sm text-failed">返回的修改记录与当前固定目标不一致，写操作已禁用。</p>}
      {meta.listError && (
        <div role="alert" className="mb-2 space-y-2 rounded-lg border border-subtle bg-raised p-2 text-xs text-failed">
          <p className="break-words">{meta.listError}</p>
          <button type="button" className={buttonClass} disabled={meta.loading} onClick={() => void refresh()}>
            {meta.loading ? '重试中…' : '重试读取修改记录'}
          </button>
        </div>
      )}
      {unverified && !pending && <div role="status" className="mb-2 text-sm">
        恢复结果待核对 · {unverified}
        <button type="button" className={buttonClass} onClick={() => void act(() => status(unverified))}>查询原操作状态</button>
      </div>}
      {actionError && <p role="alert" className="mb-2 break-words text-sm text-failed">{actionError}</p>}
      {rows.some(row => row.origin === 'restore' && row.effect_state === 'applied') && <p className="mb-2 text-xs text-secondary">此任务包含后续恢复；原测试结果早于当前文件版本，请重新验证。</p>}
      {hasExpiryRisk && <p role="status" className="mb-2 text-xs text-failed">部分记录的恢复快照可能已到期或不可用，请核对后再操作。</p>}
      {notice && <p role="status" className="mb-2 text-xs">{notice}</p>}

      {batchAlreadyVisible && (
        <div className="mb-3 flex flex-wrap items-center gap-2 rounded-lg border border-subtle bg-raised p-2 text-xs" role="region" aria-label="批量操作栏">
          <span className="font-medium">已选 {selectedFileCount} 个文件（{selected.length} 条修改记录）</span>
          <button type="button" className={buttonClass} disabled={!selected.length || writeBlocked || allSelectedReviewed} onClick={() => void reviewIds(selected, selection)}>{focusedRow ? '批量标记已审阅' : '标记已审阅'}</button>
          <button type="button" className={buttonClass} disabled={!selected.length || writeBlocked} onClick={() => void preview(selected, undefined, selection)}>{focusedRow ? '批量预览撤销' : '预览撤销'}</button>
          {rows.some(r => ['prepared','outcome_unknown'].includes(r.effect_state)) && <button type="button" className={buttonClass} disabled={!selected.length || writeBlocked} onClick={() => void act(async () => {await client.reconcileChanges(workspaceId, sessionId, {...params, command_id: commandId(), change_ids: selected}); await refresh()})}>核对修改记录</button>}
          <button type="button" className={buttonClass} disabled={!selected.length || writeBlocked} title="普通快照默认保留 30 天，固定后不受自动清理影响" onClick={() => void pinSnapshots(selected)}>{focusedRow ? '批量固定快照' : '固定保留快照'}</button>
          <span className="text-secondary">普通快照保留 30 天</span>
          <button type="button" className={buttonClass} onClick={() => { setSelection({}); invalidatePreview() }}>清空选择</button>
        </div>
      )}

      {previewing === 'files' && previewIndicator}
      {!operation?.items.some(item => item.hunk_ids?.length) && shownReceipt}

      {page !== null && rows.length === 0 ? (
        <div className="rounded-lg border border-subtle bg-raised p-3 text-xs space-y-1">
          <p className="text-sm font-medium">本次任务没有可展示的文件修改。</p>
          <p className="text-secondary">未产生受控文本写入记录；工作区仍可能包含命令或外部修改，可通过下方命令记录或整个工作区 Git 差异进一步查看。</p>
        </div>
      ) : !page && meta.loading ? (
        <p role="status" className="text-xs text-secondary">正在读取修改记录…</p>
      ) : rows.length > 0 && (
        <div className={`grid min-w-0 gap-3 ${layout === 'wide' && showListPane ? 'grid-cols-[12rem_minmax(0,1fr)]' : 'grid-cols-1'}`}>
          {showListPane && !hideListOnMobileDetail && (
            <div className="min-w-0 space-y-2">
              {!singleRecordOnly && (
                <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                  <p>
                    {page?.next_cursor
                      ? `已加载 ${loadedFileCount} 个文件（${rows.length} 条记录，列表尚不完整）`
                      : `${loadedFileCount} 个文件 · 已审阅 ${reviewedCount}/${rows.length} 条记录`}
                  </p>
                  {(rows.length > 1 || gapPaths.size > 0 || timeline) && (
                    <label className="flex items-center gap-1 text-xs">
                      <input type="checkbox" checked={timeline} onChange={e => setTimeline(e.target.checked)} />
                      修改时间线
                    </label>
                  )}
                </div>
              )}
              {groupEntries.map(([key, chain]) => {
                const {path, destination_path} = chain[0]
                const hasGap = gapPaths.has(path)
                return <div key={key} className="min-w-0 rounded-lg border border-subtle p-2">
                  <p className="break-all font-mono text-xs">{path}{destination_path && ` → ${destination_path}`}</p>
                  {!timeline && (chain.length > 1 || hasGap) && (
                    <p className="my-1 break-all text-xs text-secondary">
                      {chain.length > 1 ? `${chain.length} 次连续记录` : '存在修改间隔'}
                      {hasGap ? ' · 跨间隔修改不合并，可切换时间线逐条查看' : ' · 可合并查看；存在间隔时请切换时间线'}
                    </p>
                  )}
                  {(timeline ? chain : [chain.at(-1)!]).map(row => {
                    const ids = timeline ? [row.change_id] : chain.map(item => item.change_id)
                    const checked = ids.every(id => selected.includes(id))
                    const partial = !checked && ids.some(id => selected.includes(id))
                    const selectionLabel = timeline ? `选择 ${path} 第 ${row.workspace_sequence} 次修改` : `选择 ${path} 的 ${ids.length} 次已加载修改`
                    return <div key={row.change_id} className="mt-2 flex min-w-0 flex-wrap items-center gap-2 text-xs">
                      {!singleRecordOnly && (
                        <label className="flex items-center gap-1">
                          <input
                            type="checkbox"
                            aria-label={selectionLabel}
                            checked={checked}
                            ref={element => {if (element) element.indeterminate = partial}}
                            onChange={e => toggle(ids, e.target.checked)}
                          />
                          {timeline ? `#${row.workspace_sequence}` : '选择'}
                        </label>
                      )}
                      <button
                        type="button"
                        ref={el => { if (el) listRowRefs.current.set(row.change_id, el); else listRowRefs.current.delete(row.change_id) }}
                        className={buttonClass}
                        disabled={selectorMismatch}
                        onClick={() => void showDiff(row, false, ids, { focusHeading: true })}
                      >
                        {isSingleFileView && userCollapsed ? '展开历史差异' : '查看历史 Diff'}
                      </button>
                      {!singleRecordOnly && <span>{row.review_state === 'reviewed' ? '已审阅' : '待审阅'} · {label(row.restore_support)}</span>}
                      {singleRecordOnly && row.restore_support !== 'ready' && <span>{label(row.restore_support)}</span>}
                      {singleRecordOnly && (
                        <details open={moreOpen}>
                          <summary
                            className={`${buttonClass} cursor-pointer list-none`}
                            onClick={event => {
                              event.preventDefault()
                              setMoreOpen(value => !value)
                            }}
                          >
                            更多操作
                          </summary>
                          {moreOpen && (
                            <div className="mt-2 space-y-2 rounded border border-subtle bg-raised p-2">
                              <label className="flex items-center gap-1">
                                <input
                                  type="checkbox"
                                  aria-label={selectionLabel}
                                  checked={checked}
                                  onChange={e => toggle(ids, e.target.checked)}
                                />
                                选择（用于导出历史补丁等）
                              </label>
                              {row.operation !== 'delete' && (
                                <button type="button" className={buttonClass} onClick={() => onOpenFile?.({kind: 'workspace', path: row.destination_path ?? row.path})}>
                                  打开当前文件
                                </button>
                              )}
                            </div>
                          )}
                        </details>
                      )}
                      <p className="w-full break-words text-secondary">
                        {row.origin === 'restore' ? '用户恢复' : '受控工具'} · {operations[row.operation] ?? '文件修改'} · {formatLineDelta(timeline ? [row] : chain, diff)}
                        {row.restore_reason ? ' · ' + row.restore_reason : row.omission_reason ? ' · ' + row.omission_reason : ''}
                      </p>
                    </div>
                  })}
                  {!timeline && chain.length > 1 && (
                    <button type="button" className={`${buttonClass} mt-2`} onClick={() => toggle(chain.map(r => r.change_id), true)}>
                      选择此文件的已加载修改链
                    </button>
                  )}
                </div>
              })}
              {page?.next_cursor && <button type="button" className={buttonClass} onClick={() => void refresh(true)}>加载更多（当前列表尚不完整）</button>}
            </div>
          )}

          {showDetailPane && (
            <div className="min-w-0 space-y-2">
              {focusedRow ? (
                <>
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        {!isSingleFileView && (
                          <button type="button" className={buttonClass} onClick={returnToList}>返回文件清单</button>
                        )}
                        <h3 ref={diffHeading} tabIndex={-1} className="break-all font-mono text-xs font-medium">
                          {focusedRow.path}{focusedRow.destination_path && ` → ${focusedRow.destination_path}`}
                        </h3>
                        <span className="text-xs text-secondary">
                          {operations[focusedRow.operation] ?? '文件修改'} · {formatLineDelta(timeline ? [focusedRow] : focusedChain, diff)}
                          {focusedRow.restore_support !== 'ready' ? ` · ${label(focusedRow.restore_support)}` : ''}
                        </span>
                      </div>
                      {(focusedRow.restore_reason || focusedRow.omission_reason) && (
                        <p className="mt-1 text-xs text-secondary">
                          {focusedRow.restore_reason ?? focusedRow.omission_reason}
                        </p>
                      )}
                    </div>
                    {isSingleFileView && (
                      <div className="flex flex-wrap items-center gap-1.5 text-xs">
                        {(focusedChain.length > 1 || gapPaths.size > 0) && (
                          <button type="button" className={buttonClass} onClick={() => setTimeline(true)}>修改时间线</button>
                        )}
                        <button type="button" className={buttonClass} onClick={() => { setUserCollapsed(true); setFocused(null); setDiff(null); setDiffError(null); setMoreOpen(false); setHunkPickerOpen(false) }}>收起</button>
                      </div>
                    )}
                  </div>

                  {diffLoading && !diff && <p role="status" className="text-xs text-secondary">正在读取历史差异…</p>}

                  {diffError && (
                    <div role="alert" className="space-y-2 rounded border border-subtle bg-raised p-2 text-xs text-failed">
                      <p className="break-words">{diffError}</p>
                      <button
                        type="button"
                        className={buttonClass}
                        disabled={diffLoading || selectorMismatch}
                        onClick={() => void showDiff(focusedRow, Boolean(diff), focusedActionIds, { focusHeading: true })}
                      >
                        {diff ? '重试加载完整差异' : '重试加载差异'}
                      </button>
                    </div>
                  )}

                  {diff && <>
                    {(!diff.complete || diff.next_offset !== null) && (
                      <p role="status" className="text-xs text-failed">当前差异已截断，仅展示部分内容。</p>
                    )}
                    {diff.text_before && diff.text_after && diff.text_before.utf8_bom !== diff.text_after.utf8_bom && <p className="text-xs">UTF-8 BOM：{diff.text_after.utf8_bom ? '已添加' : '已移除'}</p>}
                    {diff.text_before && diff.text_after && diff.text_before.ends_with_newline !== diff.text_after.ends_with_newline && <p className="text-xs">末尾换行：{diff.text_after.ends_with_newline ? '已添加' : '已移除'}</p>}
                    {diff.before?.mode !== diff.after?.mode && <p className="text-xs">权限：{diff.before?.mode?.toString(8) ?? '无'} → {diff.after?.mode?.toString(8) ?? '无'}</p>}
                    {diff.diff
                      ? <Diff value={diff.diff} defaultSplit={layout !== 'compact'}/>
                      : <p className="rounded border border-subtle bg-raised p-2 text-xs text-secondary">
                          {diff.restore_reason || focusedRow.omission_reason || focusedRow.restore_reason || diff.hunk_reason || '此记录没有可显示的文本差异（可能为二进制文件、大文件或元信息变更）。'}
                        </p>
                    }
                    {diff.next_offset !== null && <button type="button" className={buttonClass} onClick={() => void showDiff(focusedRow, true)}>继续加载完整差异</button>}
                  </>}

                  <div className="flex flex-wrap items-center gap-2 pt-1 text-xs">
                    <button
                      type="button"
                      className={buttonClass}
                      disabled={writeBlocked || !focusedHasUnreviewed}
                      onClick={() => void reviewIds(focusedActionIds, focusedActionVersions)}
                    >
                      {focusedHasUnreviewed ? '标记已审阅' : '已审阅'}
                    </button>
                    <button
                      type="button"
                      className={buttonClass}
                      disabled={writeBlocked}
                      onClick={() => void preview(focusedActionIds, undefined, focusedActionVersions)}
                    >
                      预览撤销
                    </button>
                    {rows.some(r => focusedActionIds.includes(r.change_id) && ['prepared','outcome_unknown'].includes(r.effect_state)) && (
                      <button type="button" className={buttonClass} disabled={writeBlocked} onClick={() => void act(async () => {await client.reconcileChanges(workspaceId, sessionId, {...params, command_id: commandId(), change_ids: focusedActionIds}); await refresh()})}>
                        核对修改记录
                      </button>
                    )}
                    {diff && !!diff.hunks?.length && (
                      <button
                        type="button"
                        className={buttonClass}
                        aria-expanded={hunkPickerOpen}
                        onClick={() => setHunkPickerOpen(value => !value)}
                      >
                        {hunkPickerOpen ? '收起修改块选择' : '按修改块撤销'}
                      </button>
                    )}
                    <details open={moreOpen}>
                      <summary
                        className={`${buttonClass} cursor-pointer list-none`}
                        onClick={event => {
                          event.preventDefault()
                          setMoreOpen(value => !value)
                        }}
                      >
                        更多操作
                      </summary>
                      {moreOpen && (
                        <div className="mt-2 min-w-0 space-y-2 rounded-lg border border-subtle bg-raised p-2 text-xs">
                          <div className="flex flex-wrap items-center gap-2">
                            <label className="flex items-center gap-1">
                              <input
                                type="checkbox"
                                aria-label={timeline ? `选择 ${focusedRow.path} 第 ${focusedRow.workspace_sequence} 次修改` : `选择 ${focusedRow.path} 的 ${focusedActionIds.length} 次已加载修改`}
                                checked={focusedActionIds.every(id => selected.includes(id))}
                                ref={element => {
                                  if (element) {
                                    const all = focusedActionIds.every(id => selected.includes(id))
                                    const some = focusedActionIds.some(id => selected.includes(id))
                                    element.indeterminate = !all && some
                                  }
                                }}
                                onChange={e => toggle(focusedActionIds, e.target.checked)}
                              />
                              选择（用于导出历史补丁等）
                            </label>
                            {selected.length > 0 && !batchAlreadyVisible && (
                              <button type="button" className={buttonClass} onClick={() => { setSelection({}); invalidatePreview() }}>
                                清空选择
                              </button>
                            )}
                          </div>
                          <div className="flex flex-wrap items-center gap-2">
                            {focusedRow.operation !== 'delete' && (
                              <button type="button" className={buttonClass} onClick={() => onOpenFile?.({kind: 'workspace', path: focusedRow.destination_path ?? focusedRow.path})}>
                                打开当前文件
                              </button>
                            )}
                            <button
                              type="button"
                              className={buttonClass}
                              disabled={writeBlocked}
                              title="普通快照默认保留 30 天"
                              onClick={() => void pinSnapshots(focusedActionIds)}
                            >
                              固定保留快照
                            </button>
                          </div>
                          <p className="text-secondary">保留策略：普通快照默认保留 30 天，固定后不受自动清理影响。</p>
                          <p className="break-all text-secondary">
                            版本与磁盘状态：变更前 {short(diff?.before?.sha256 ?? focusedRow.before.sha256)} → 变更后 {short(diff?.after?.sha256 ?? focusedRow.after.sha256)} · 当前磁盘：{label(diff?.restore_support ?? focusedRow.restore_support)}
                          </p>
                        </div>
                      )}
                    </details>
                  </div>

                  {diff && !!diff.hunks?.length && hunkPickerOpen && <fieldset className="min-w-0 rounded-lg border border-subtle p-2">
                    <legend className="px-1 text-xs font-medium">选择要撤销的修改块</legend>
                    <p className="text-xs text-secondary">预览将检查后续编辑是否能保留。</p>
                    {diff.hunks.map((hunk, index) => <label key={hunk.hunk_id} className="my-2 flex min-w-0 items-start gap-2 text-xs">
                      <input type="checkbox" className="shrink-0" checked={selectedHunks.includes(hunk.hunk_id)} onChange={event => toggleHunk(hunk.hunk_id, event.target.checked)}/>
                      <span className="min-w-0"><span>修改块 {index + 1} · A {hunk.before_start} 行起 / {hunk.before_count} 行 → B {hunk.after_start} 行起 / {hunk.after_count} 行</span>
                      <code className="block whitespace-pre-wrap break-all">{hunk.excerpt}</code></span>
                    </label>)}
                    <button type="button" className={buttonClass} disabled={!selectedHunks.length || writeBlocked} onClick={() => void preview([diff.change.change_id], selectedHunks, {[diff.change.change_id]: diff.change.row_version})}>预览撤销 {selectedHunks.length} 个修改块</button>
                  </fieldset>}
                  {previewing === 'hunks' && previewIndicator}
                  {operation?.items.some(item => item.hunk_ids?.length) && shownReceipt}
                  {diff?.hunk_reason && <p className="text-xs text-secondary">{diff.hunk_reason}</p>}
                </>
              ) : (
                !isSingleFileView && <p className="text-sm text-secondary">选择一个历史 Diff 开始审阅。</p>
              )}
            </div>
          )}
        </div>
      )}
      <ChangeDelivery client={client} workspaceId={workspaceId} sessionId={sessionId} params={params} rows={selectedRows} viewDigest={page?.view_digest ?? ""} disabled={writeBlocked} hasChanges={rows.length > 0}/>
    </div>
  </section>
}
