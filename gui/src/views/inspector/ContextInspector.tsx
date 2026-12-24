import { useEffect, useRef, useState } from 'react'
import type { ContextRunLabel, RequestContextInspection, RequestContextSource, ResolvedContext } from '../../api/management'
import { inspectorResourceKey, useInspectorResource } from '../../state/inspectorResources'
import { Card, FieldList } from '../management/components'
import { buttonClass, fieldClass } from '../management/styles'
import type { InspectorBodyProps } from './InspectorBodyProps'
import { formatTimestamp } from '../lib/labels'

const purposeLabels: Record<string, string> = { agent: '对话执行', outcome_intent: '任务目标', compaction: '压缩' }
const requestStates: Record<string, string> = { admitted: '已受理', completed: '已完成', failed: '失败', cancelled: '已取消' }
const sourceStates: Record<string, string> = {
  included: '已纳入请求', omitted: '未纳入', discovered: '已发现', summarized: '仅摘要引用',
  stale: '版本已变化', unavailable: '不可用',
}
const currentStates: Record<string, string> = {
  matches: '当前文件与记录版本一致', stale: '当前文件已变化，历史正文不可用',
  unavailable: '当前文件不可读取', workspace_unavailable: '当前工作区不可读取',
  not_checked_budget: '达到本次版本校验预算，尚未校验',
  not_recorded: '仅记录片段摘要，未记录完整文件版本',
}
const sourceScopes: Record<string, string> = { '.': '整个工作区', global: '全局', workspace: '工作区', session: '会话' }
const evidenceStates: Record<string, string> = {
  matches_observed_files: '已观察文件与记录版本一致；范围外仍未验证',
  stale: '文件版本已变化，需要重新验证',
  unversioned: '缺少文件版本，不能作为当前版本测试通过的依据',
  unavailable: '当前版本无法核对，需要重新验证',
}
const executionStates: Record<string, string> = {
  passed: '通过', exited: '已退出', failed: '失败', unknown: '结果未知',
  cancelled: '已取消', interrupted: '已中断', timed_out: '超时',
}
const historyLabels: Record<string, string> = {
  goals: '用户消息', constraints: '请求规则', facts: '命令结果', executions: '历史工具执行',
}
const runTitle = (run: ContextRunLabel) => run.task_title
  ? [run.task_title, run.node_title ?? '对话运行'].join(' · ')
  : run.label

function ContextUnavailable({ message }: { message: string }) {
  return <section className="flex h-full flex-col overflow-y-auto" aria-label="上下文" data-inspector-kind="context">
    <h2 className="px-4 pt-4 pb-2 text-xs font-medium tracking-wide text-secondary">上下文</h2>
    <p className="px-4 pb-4 text-sm text-secondary">{message}</p>
  </section>
}

function ListField({ label, values }: { label: string; values: string[] }) {
  if (values.length === 0) return null
  return <div className="asset-field"><dt>{label}</dt><dd><ul className="space-y-1">{values.map((value, index) => <li key={`${label}:${index}`}>{value}</li>)}</ul></dd></div>
}

function canOpenSourcePath(source: RequestContextSource): boolean {
  return Boolean(
    source.path &&
    source.current_status !== 'unavailable' &&
    source.current_status !== 'workspace_unavailable',
  )
}

function openUnavailableReason(source: RequestContextSource): string {
  if (!source.path) return '该来源未绑定工作区路径，无法作为文件打开。'
  return currentStates[source.current_status] ?? '当前来源不可读取。'
}

function SourceRow({ source, onOpenFile }: {
  source: RequestContextSource
  onOpenFile?: InspectorBodyProps['onOpenFile']
}) {
  const range = source.start_line != null && source.end_line != null
    ? `第 ${source.start_line}–${source.end_line} 行${source.extent === 'signature' ? '（签名片段）' : source.extent === 'line_prefix' ? '（有界片段）' : ''}`
    : null
  const bytes = source.start_byte != null && source.end_byte != null
    ? `${source.byte_domain === 'decoded_utf8' ? 'UTF-8 内容字节（不含 BOM）' : 'Artifact 字节'} [${source.start_byte}, ${source.end_byte})` : null
  const isPartial = source.state === 'summarized' || source.extent === 'signature' || source.extent === 'line_prefix'
  const isUnavailable = source.state === 'unavailable' || source.state === 'omitted' || source.body_status === 'omitted_sensitive'
  return (
    <li className="rounded-[8px] border border-subtle p-2.5">
      <div className="flex items-start justify-between gap-2">
        <p className="min-w-0 flex-1 break-words font-medium">{source.label}</p>
        {canOpenSourcePath(source) && onOpenFile && (
          <button
            type="button"
            className={buttonClass}
            onClick={() => onOpenFile({
              kind: 'workspace',
              path: source.path!,
              ...(source.start_line != null ? { line: source.start_line } : {}),
            })}
          >
            打开来源
          </button>
        )}
      </div>
      <p className="mt-1 text-xs text-secondary">{sourceStates[source.state] ?? source.state} · {source.reason_label}</p>
      {source.scope && (
        <p className="text-xs text-secondary">
          作用域：{source.kind === 'project_instruction' || source.kind === 'instruction_candidate'
            ? (source.scope === '.' ? '整个工作区' : source.scope)
            : sourceScopes[source.scope] ?? source.scope}
        </p>
      )}
      {range && <p className="text-xs text-secondary">{range}</p>}
      {bytes && <p className="text-xs text-secondary">{bytes}</p>}
      {(source.count ?? 1) > 1 && <p className="text-xs text-secondary">共 {source.count} 项</p>}
      {source.targets && source.targets.length > 0 && (
        <p className="break-words text-xs text-secondary">
          适用目标：{source.targets.slice(0, 4).join('、')}{source.targets.length > 4 && `，共 ${source.targets.length} 项`}
        </p>
      )}
      {currentStates[source.current_status] && <p className="text-xs text-secondary">{currentStates[source.current_status]}</p>}
      {source.state === 'summarized' && (
        <p className="text-xs text-blocked">仅摘要引用：当前请求没有该文件完整原文；摘要未经事实验证，且不会展示受保护正文。</p>
      )}
      {isPartial && source.state !== 'summarized' && (
        <p className="text-xs text-secondary">截断提示：仅纳入局部片段，编辑前请读取完整源码。</p>
      )}
      {isUnavailable && (
        <p className="text-xs text-secondary">未纳入或受限：{openUnavailableReason(source)}</p>
      )}
      {!canOpenSourcePath(source) && !isUnavailable && (
        <p className="text-xs text-secondary">{openUnavailableReason(source)}</p>
      )}
      <details className="mt-1.5 text-xs text-secondary">
        <summary className="cursor-pointer">版本与证据</summary>
        <dl className="break-all">
          <dt>来源标识</dt><dd>{source.source_id}</dd>
          {source.version && <><dt>{source.kind === 'project_instruction' ? '来源格式' : '记录版本'}</dt><dd>{source.version}</dd></>}
          {source.content_sha256 && <><dt>SHA-256（{source.hash_domain}）</dt><dd>{source.content_sha256}</dd></>}
          {source.byte_count != null && <><dt>记录内容字节数</dt><dd>{source.byte_count}</dd></>}
          {source.evidence_refs?.map(ref => <dd key={ref}>{ref}</dd>)}
          {source.targets && source.targets.length > 4 && <><dt>全部适用目标</dt><dd>{source.targets.join('、')}</dd></>}
        </dl>
      </details>
    </li>
  )
}

function SourcesList({ group, emptyText, onOpenFile }: {
  group: RequestContextInspection['groups'][number] | undefined
  emptyText: string
  onOpenFile?: InspectorBodyProps['onOpenFile']
}) {
  if (!group) return null
  return (
    <div className="space-y-1.5">
      <h4 className="text-xs font-medium text-secondary">{group.label}</h4>
      {group.sources.length === 0 ? (
        <p className="text-xs text-secondary">{emptyText}</p>
      ) : (
        <ul className="space-y-2" aria-label={group.label}>
          {group.sources.map((source, index) => (
            <SourceRow key={`${source.kind}:${source.source_id}:${source.state}:${index}`} source={source} onOpenFile={onOpenFile} />
          ))}
        </ul>
      )}
    </div>
  )
}

function ContextBody({ value, onNavigate, onOpenFile, onHistoryPage, controls }: {
  value: ResolvedContext
  onNavigate?: InspectorBodyProps['onNavigate']
  onOpenFile?: InspectorBodyProps['onOpenFile']
  onHistoryPage?: (page: number) => void
  controls?: React.ReactNode
}) {
  const prompt = value.prompt_constraints
  const selectedRun = value.available_runs.find(run => run.agent_run_id === value.agent_run_id)
    ?? value.available_runs[0]
  if (value.status === 'not_started' || value.agent_run_id === null) {
    return (
      <div className="px-4 py-3 text-sm text-secondary">
        <p>暂无运行上下文</p>
        {onNavigate && (
          <div className="mt-3 flex flex-wrap gap-2">
            <button type="button" className={buttonClass} onClick={() => onNavigate({ kind: 'knowledge', section: 'profile' })}>查看项目画像</button>
            <button type="button" className={buttonClass} onClick={() => onNavigate({ kind: 'knowledge', section: 'preferences' })}>查看行为偏好</button>
          </div>
        )}
      </div>
    )
  }

  const ri = value.request_inspection
  const fileGroup = ri?.groups.find(group => group.key === 'files')
  const ruleGroup = ri?.groups.find(group => group.key === 'rules')
  const knowledgeGroup = ri?.groups.find(group => group.key === 'knowledge')
  const summaryGroup = ri?.groups.find(group => group.key === 'summary')
  const extraGroups = ri?.groups.filter(group => !['files', 'rules', 'knowledge', 'summary'].includes(group.key)) ?? []
  const fileCollectionMissing = !ri || ri.status === 'not_recorded' || ri.status === 'no_requests'
  const fileCoverageIncomplete = Boolean((ri?.unknown_access_count ?? 0) > 0 || ri?.coverage === 'partial' || (ri?.omitted_count ?? 0) > 0)

  return (
    <div className="flex flex-col gap-3 px-4 pb-4 pt-3 text-sm">
      {value.refresh_status !== 'ok' && (
        <p role="status" className="text-blocked">偏好刷新已降级；以下仍是该运行保存的快照。</p>
      )}

      <section aria-label="这次参考了什么" className="space-y-3">
        <div className="flex items-baseline justify-between gap-2">
          <h3 className="text-xs font-medium tracking-wide text-secondary">这次参考了什么</h3>
          {ri?.status === 'no_requests' && <span className="text-xs text-secondary">本运行尚无模型请求</span>}
        </div>
        {ri?.message && <p role="status" className="rounded-[8px] border border-subtle bg-raised p-2.5 text-xs text-secondary">{ri.message}</p>}

        {/* 1. 文件 */}
        <Card title="文件">
          {fileCollectionMissing ? (
            <p className="text-xs text-secondary">
              {ri?.status === 'no_requests'
                ? '本运行尚未发起模型请求，暂无文件引用记录。'
                : '未采集本轮请求的文件检索明细（不代表未参考工作区文件）。'}
            </p>
          ) : (
            <SourcesList
              group={fileGroup}
              emptyText={fileCoverageIncomplete ? '本次未列出具体文件，但存在未完整采集的访问。' : '本次请求未引用工作区文件。'}
              onOpenFile={onOpenFile}
            />
          )}
          {ri?.coverage === 'partial' && <p role="status" className="text-xs text-blocked">部分适用规则或文件未能完整加载。</p>}
          {(ri?.unknown_access_count ?? 0) > 0 && (
            <p role="status" className="text-xs text-blocked">存在 {ri!.unknown_access_count} 次路径覆盖未知的访问，不能视为完整文件覆盖或未使用。</p>
          )}
          {(ri?.omitted_count ?? 0) > 0 && (
            <p role="status" className="text-xs text-secondary">未纳入或省略明细：{ri!.omitted_count} 项。</p>
          )}
        </Card>

        {/* 2. 指令（规则、提示约束、画像、偏好与知识） */}
        <Card title="指令">
          <SourcesList group={ruleGroup} emptyText="未记录项目规则文件。" onOpenFile={onOpenFile} />
          <SourcesList group={knowledgeGroup} emptyText="本次未记录额外知识或 Skill 条目。" onOpenFile={onOpenFile} />
          {extraGroups.map(group => (
            <SourcesList key={group.key} group={group} emptyText="没有可展示的已记录来源。" onOpenFile={onOpenFile} />
          ))}

          {prompt === undefined ? (
            <p className="text-xs text-secondary">运行准入时的提示词约束未采集（不代表未使用）。</p>
          ) : (
            <div className="space-y-2">
              <h4 className="text-xs font-medium text-secondary">{ri ? '运行准入时的提示约束' : '提示词约束'}</h4>
              {prompt.message && <p role="status" className="text-xs text-secondary">{prompt.message}</p>}
              {prompt.sections.map(section => (
                <section key={section.kind} className="rounded-[8px] border border-subtle p-2">
                  <p className="text-xs font-medium">{section.label} · {section.available ? '已记录' : '未采集/缺失'}</p>
                  <p className="text-xs text-secondary">{section.summary}</p>
                  {section.sources && section.sources.length > 0 && (
                    <ul className="mt-2 space-y-1 text-xs text-secondary">
                      {section.sources.map(source => (
                        <li key={`${source.path}:${source.scope}`} className="flex flex-wrap items-center justify-between gap-2">
                          <span className="break-all">{source.path} · {source.scope} · {source.byte_count} bytes</span>
                          {onOpenFile && (
                            <button type="button" className={buttonClass} onClick={() => onOpenFile({ kind: 'workspace', path: source.path })}>
                              打开来源
                            </button>
                          )}
                        </li>
                      ))}
                    </ul>
                  )}
                </section>
              ))}
            </div>
          )}

          <details open={value.profile !== null || undefined}>
            <summary className="cursor-pointer text-xs text-secondary">项目画像</summary>
            {value.profile ? (
              <div className="mt-1.5 space-y-1">
                <p className="font-medium">{value.profile.name}</p>
                {value.profile.summary && <p className="text-xs text-secondary">{value.profile.summary}</p>}
                <dl className="asset-fields">
                  <ListField label="目标" values={value.profile.goals} />
                  <ListField label="技术栈" values={value.profile.tech_stack} />
                  <ListField label="约束" values={value.profile.constraints} />
                  <ListField label="约定" values={value.profile.conventions} />
                </dl>
              </div>
            ) : (
              <p className="mt-1 text-xs text-secondary">{value.refresh_status !== 'ok' ? '项目画像未采集' : '未配置项目画像'}</p>
            )}
            {onNavigate && <button type="button" className={`${buttonClass} mt-2`} onClick={() => onNavigate({ kind: 'knowledge', section: 'profile' })}>查看项目画像</button>}
          </details>

          <details open={value.preferences.length > 0 || undefined}>
            <summary className="cursor-pointer text-xs text-secondary">偏好（{value.preferences.length}）</summary>
            {value.preferences.length === 0 ? (
              <p className="mt-1 text-xs text-secondary">{value.refresh_status !== 'ok' ? '行为偏好未采集' : '暂无适用的行为偏好'}</p>
            ) : (
              <div className="mt-1.5 space-y-2">
                {value.preferences.map((preference, index) => (
                  <div key={`${preference.statement}:${index}`} className="rounded-[8px] border border-subtle p-2">
                    <p>{preference.statement}</p>
                    <p className="text-xs text-secondary">{preference.scope} · 修订 r{preference.revision}</p>
                  </div>
                ))}
              </div>
            )}
            {value.omitted_count > 0 && <p className="mt-1 text-xs text-blocked">省略 {value.omitted_count} 条（超出展示上限或受保护）。</p>}
            {onNavigate && <button type="button" className={`${buttonClass} mt-2`} onClick={() => onNavigate({ kind: 'knowledge', section: 'preferences' })}>查看行为偏好</button>}
          </details>

          <details open={value.knowledge.length > 0 || undefined}>
            <summary className="cursor-pointer text-xs text-secondary">知识（{value.knowledge.length}）</summary>
            {value.knowledge.length === 0 ? (
              <p className="mt-1 text-xs text-secondary">本次未引用知识库条目</p>
            ) : (
              <div className="mt-1.5 space-y-2">
                {value.knowledge.map((item, index) => (
                  <div key={`${item.revision?.statement ?? 'missing'}:${index}`} className="rounded-[8px] border border-subtle p-2">
                    <p>{item.revision?.statement ?? '历史修订正文不可用（未提供可公开展示的正文）。'}</p>
                    <p className="text-xs text-secondary">冻结修订 r{item.selection.revision}</p>
                  </div>
                ))}
              </div>
            )}
            {onNavigate && <button type="button" className={`${buttonClass} mt-2`} onClick={() => onNavigate({ kind: 'knowledge', section: 'knowledge' })}>查看知识库</button>}
          </details>
        </Card>

        {/* 3. 历史（摘要、检查点与压缩证据） */}
        <Card title="历史">
          {!ri ? (
            <p className="text-xs text-secondary">未采集本轮请求的历史压缩与检查点信息。</p>
          ) : (
            <>
              {(ri.compaction_boundary ?? 0) > 0 && <p className="text-xs text-secondary">此请求已应用压缩边界（更早对话仅保留压缩证据与摘要）。</p>}
              <SourcesList group={summaryGroup} emptyText="本次请求未经过历史压缩摘要。" onOpenFile={onOpenFile} />
              {ri.evidence_bundles?.map(bundle => (
                <div key={bundle.entry_id} className="space-y-2 rounded-[8px] border border-subtle p-2.5">
                  <p className="text-xs font-medium">压缩证据与当前版本</p>
                  {bundle.message && <p role="status" className="text-xs text-secondary">{bundle.message}</p>}
                  {bundle.value && (
                    <>
                      <p className="text-xs text-secondary">
                        用户消息引用 {bundle.value.goals.length}{bundle.value.history && ' 条投影 / 共 ' + bundle.value.history.goals_count} 条。模型摘要与建议未经验证。
                      </p>
                      {bundle.value.facts.map((fact, index) => (
                        <div key={`${fact.execution_id}:${index}`} className="rounded-[8px] border border-subtle p-2">
                          <p className="text-xs font-medium">
                            {fact.kind === 'test_result' ? '测试命令历史结果' : fact.kind === 'validation_result' ? '验证命令历史结果' : '普通命令历史结果'}
                            {' · '}{executionStates[fact.status] ?? '已记录'}{fact.exit_code != null ? ` · exit ${fact.exit_code}` : ''}
                          </p>
                          <p className="text-xs text-secondary">{evidenceStates[fact.current_status] ?? fact.current_status}</p>
                          <details className="mt-1 text-xs text-secondary">
                            <summary className="cursor-pointer">来源与文件版本</summary>
                            <p className="break-all">{fact.execution_id} · {fact.validator_kind ?? '未识别为验证命令'}</p>
                            {fact.files.map(file => <p key={file.path} className="break-all">{file.path} · {file.sha256}</p>)}
                            {fact.artifact_ids.map(id => <p key={id} className="break-all">{id}</p>)}
                          </details>
                        </div>
                      ))}
                      {bundle.value.pending.length > 0 && (
                        <p className="text-xs text-secondary">保留 {bundle.value.pending.length} 项任务或执行状态；这是保存时观测，继续前需核对最新状态。</p>
                      )}
                      {(bundle.value.unknown_execution_ids.length + bundle.value.omitted_unknown_count) > 0 && (
                        <p className="text-xs text-secondary">未知路径访问：{bundle.value.unknown_execution_ids.length + bundle.value.omitted_unknown_count} 次。</p>
                      )}
                      {bundle.value.omitted_file_count > 0 && (
                        <p className="text-xs text-secondary">省略文件活动明细：{bundle.value.omitted_file_count} 项。</p>
                      )}
                    </>
                  )}
                  {bundle.history_page && (
                    <section aria-label="压缩历史" className="space-y-2">
                      <p className="text-xs font-medium">完整历史共 {bundle.history_page.total} 项 · 第 {bundle.history_page.page + 1} 页</p>
                      <ol className="space-y-2">
                        {bundle.history_page.items.map((item, index) => (
                          <li className="break-words text-xs" key={index}>
                            <p className="font-medium">{historyLabels[item.kind] ?? '历史证据'}{item.kind === 'goals' && ' · 对话记录 #' + item.reference.position}</p>
                            {item.content && <p className="whitespace-pre-wrap">{item.content}</p>}
                            {item.content_truncated && <p className="text-secondary">此处展示原文开头。其余内容请按记录位置回到原对话核对。</p>}
                            {item.kind === 'executions' && <p className="text-secondary">{String(item.reference.tool_name)} · {executionStates[String(item.reference.status)] ?? '已记录'}</p>}
                            <details className="text-secondary">
                              <summary className="cursor-pointer">证据详情</summary>
                              <pre className="whitespace-pre-wrap break-all">{JSON.stringify(item.reference, null, 2)}</pre>
                            </details>
                          </li>
                        ))}
                      </ol>
                      {onHistoryPage && (
                        <div className="flex gap-2">
                          <button type="button" className={buttonClass} disabled={bundle.history_page.page === 0} onClick={() => onHistoryPage(bundle.history_page!.page - 1)}>历史上一页</button>
                          <button type="button" className={buttonClass} disabled={!bundle.history_page.has_more} onClick={() => onHistoryPage(bundle.history_page!.page + 1)}>历史下一页</button>
                        </div>
                      )}
                    </section>
                  )}
                </div>
              ))}
            </>
          )}
        </Card>
      </section>

      {controls}

      <details className="rounded-[10px] border border-subtle bg-raised p-3 text-xs text-secondary">
        <summary className="cursor-pointer font-medium text-primary">请求编号、运行范围与统计</summary>
        <div className="mt-3 space-y-3">
          {ri && (
            <div className="space-y-1">
              {ri.context_revision != null && <p>请求 #{ri.attempt_ordinal} · 上下文版本 {ri.context_revision}</p>}
              {ri.estimated_context_tokens != null && <p>请求上下文估算 {ri.estimated_context_tokens} tokens</p>}
              {ri.estimator && <p>估算依据：程序估算 · {ri.estimator}</p>}
              {ri.conflict_audit && <p>{ri.conflict_audit}</p>}
            </div>
          )}
          <Card title="运行范围">
            {selectedRun && (
              <div className="mb-3 rounded-[8px] border border-subtle bg-base p-2">
                <p className="font-medium text-primary">{runTitle(selectedRun) ?? '当前执行运行'}</p>
                {(selectedRun.node_title || selectedRun.task_title) && (
                  <p className="text-xs text-secondary">
                    {selectedRun.node_title ? `节点：${selectedRun.node_title}` : `任务：${selectedRun.task_title}`}
                  </p>
                )}
                {selectedRun.created_at && <p className="text-xs text-secondary">创建于 {formatTimestamp(selectedRun.created_at)}</p>}
              </div>
            )}
            <FieldList items={[
              { label: '会话', value: value.session_id ? '当前会话' : '未绑定会话' },
              { label: '任务', value: value.task_run_id ? '当前选定任务' : '未选定任务' },
              { label: '状态', value: value.status === 'resolved' ? '已解析' : '尚未开始' },
            ]} />
          </Card>
        </div>
      </details>
    </div>
  )
}

/** Compact summary kept for status surfaces and pure rendering tests. */
export function contextSummary(value: ResolvedContext): string {
  return `工作空间：${value.workspace_id} · 语言：${value.language ?? '见已解析规则'} · 详细度：${value.verbosity ?? '见已解析规则'} · 约定 ${value.convention_count} · 待确认学习 ${value.pending_learning_count}`
}

/** Data-only rendering entry point; no dialog or cross-page shell is involved. */
export function ResolvedContextView({ value }: { value: ResolvedContext }) {
  return <ContextBody value={value} />
}

export function ContextInspector({ target, active, client, workspaceId, sessionId, currentTaskRunId, onNavigate, onOpenFile }: InspectorBodyProps) {
  const [selectedRun, setSelectedRun] = useState(target?.agentRunId ?? '')
  const [selectedRequest, setSelectedRequest] = useState('')
  const [historyPage, setHistoryPage] = useState(0)
  const taskRunId = target?.taskRunId ?? currentTaskRunId ?? undefined
  const selectionScope = JSON.stringify([
    sessionId ?? null,
    taskRunId ?? null,
    target?.taskRunId ?? null,
    target?.agentRunId ?? null,
  ])
  const previousSelectionScope = useRef(selectionScope)
  const selectionScopeChanged = previousSelectionScope.current !== selectionScope
  // A session/task switch is visible before the reset effect commits. Do not
  // let that one render use the old opaque run target against the new scope.
  const selectedRunForRequest = selectionScopeChanged ? target?.agentRunId ?? '' : selectedRun
  const selectedRequestForRequest = selectionScopeChanged ? '' : selectedRequest
  useEffect(() => {
    setSelectedRun(target?.agentRunId ?? '')
    setSelectedRequest('')
    setHistoryPage(0)
    previousSelectionScope.current = selectionScope
  }, [currentTaskRunId, selectionScope, target?.agentRunId, target?.taskRunId])
  const page = selectionScopeChanged ? 0 : historyPage
  const ready = client !== undefined && workspaceId !== undefined && sessionId !== undefined
  const resource = useInspectorResource(
    inspectorResourceKey('context', workspaceId, sessionId, {
      task_run_id: taskRunId,
      agent_run_id: selectedRunForRequest || undefined,
      model_request_id: selectedRequestForRequest || undefined,
      page: page ? String(page) : undefined,
    }),
    () => client!.managementQuery('context', {
      session_id: sessionId,
      task_run_id: taskRunId,
      agent_run_id: selectedRunForRequest || undefined,
      model_request_id: selectedRequestForRequest || undefined,
      ...(page ? { page } : {}),
    }),
    active && ready,
  )
  if (!ready) {
    return <ContextUnavailable message="上下文需要在已选定的会话中查看。" />
  }
  const hasSelectors = Boolean(resource.data && (resource.data.available_runs.length > 1 || (resource.data.available_requests?.length ?? 0) > 0))
  const selectorControls = resource.data && hasSelectors ? (
    <div className="flex flex-wrap gap-3 rounded-[8px] border border-subtle bg-raised p-2.5 text-xs">
      {resource.data.available_runs.length > 1 && (
        <label className="flex min-w-0 flex-1 flex-col gap-1">运行
          <select className={fieldClass} aria-label="选择上下文运行" value={selectedRunForRequest || resource.data.agent_run_id || ''} onChange={event => { setSelectedRun(event.target.value); setSelectedRequest(''); setHistoryPage(0) }}>
            {resource.data.available_runs.map((run, index) => <option key={run.agent_run_id} value={run.agent_run_id}>{run.label ?? run.task_title ?? `运行 ${index + 1}`}</option>)}
          </select>
        </label>
      )}
      {(resource.data.available_requests?.length ?? 0) > 0 && (
        <label className="flex min-w-0 flex-1 flex-col gap-1">模型请求
          <select className={fieldClass} aria-label="选择上下文请求" value={selectedRequestForRequest || 'latest'} onChange={event => { setSelectedRequest(event.target.value === 'latest' ? '' : event.target.value); setHistoryPage(0) }}>
            <option value="latest">最新请求</option>
            {resource.data.available_requests!.map(request => <option key={request.model_request_id} value={request.model_request_id}>请求 #{request.attempt_ordinal} · {purposeLabels[request.purpose] ?? '模型请求'} · {requestStates[request.state] ?? '已记录'}</option>)}
          </select>
          {(resource.data.request_list_omitted_count ?? 0) > 0 && <span className="text-secondary">仅列出最近 100 次请求。</span>}
        </label>
      )}
    </div>
  ) : null

  return <section className="flex h-full flex-col overflow-y-auto" aria-label="上下文" data-inspector-kind="context">
    <header className="flex items-center justify-between border-b border-subtle px-4 py-3">
      <div><h2 className="text-sm font-medium">上下文</h2></div>
      {resource.data && <button type="button" className={buttonClass} onClick={() => void resource.reload()} disabled={resource.loading}>刷新</button>}
    </header>
    {resource.error && <div className="px-4 pt-3"><p role="alert" className="text-sm text-failed">{resource.error}</p><button type="button" className={buttonClass} onClick={() => void resource.reload()}>重试</button></div>}
    {!resource.data && resource.loading && <p role="status" className="p-4 text-sm text-secondary">正在读取实际上下文…</p>}
    {resource.data && <ContextBody value={resource.data} onNavigate={onNavigate} onOpenFile={onOpenFile} onHistoryPage={setHistoryPage} controls={selectorControls} />}
    {!resource.data && !resource.loading && !resource.error && <p role="status" className="p-4 text-sm text-secondary">暂时没有可显示的上下文。</p>}
  </section>
}
