import '../../styles/preferences.css'
import type { ApiClient } from '../../api/client'
import type { Scope } from '../../api/management'
import type { DirtyGuard, ToolsSection } from '../../state/navigation'
import type { ToolCatalogWire } from '../../api/types'
import { useEffect, useState } from 'react'
import { SkillManager } from '../SkillManager'
import { McpManager } from '../McpManager'
import { useManagementMutate, useWorkspaceName } from '../management/hooks'
import { buttonClass } from '../management/styles'
import { PageScaffold } from '../pages/PageScaffold'

const SECTION_LABELS: Record<ToolsSection, string> = {
  catalog: '工具目录',
  skills: 'Skills',
  mcp: 'MCP 服务',
}

interface ToolPresentation {
  purpose: string
  permission: string
  limits: string
}

const TOOL_PRESENTATIONS: Record<string, ToolPresentation> = {
  read: {
    purpose: '读取文件内容',
    permission: '只读 · 工作区文件',
    limits: '受工作区路径边界与单次读取字节/行数上限约束。',
  },
  ls: {
    purpose: '列出目录内容',
    permission: '只读 · 工作区目录',
    limits: '受工作区路径边界与返回条目上限约束。',
  },
  find: {
    purpose: '按名称或模式查找文件',
    permission: '只读 · 工作区文件',
    limits: '受工作区路径边界与匹配数量上限约束。',
  },
  grep: {
    purpose: '在文件中搜索文本或正则',
    permission: '只读 · 工作区文件',
    limits: '受工作区路径边界、单文件大小与结果条数上限约束。',
  },
  code_symbols: {
    purpose: '查询代码符号定义与结构',
    permission: '只读 · 代码索引',
    limits: '仅返回结构片段，编辑前仍需读取完整源码。',
  },
  code_references: {
    purpose: '查找代码符号的引用位置',
    permission: '只读 · 代码索引',
    limits: '仅覆盖可解析的引用范围，受结果条数上限约束。',
  },
  code_related_tests: {
    purpose: '查找与目标文件相关的测试',
    permission: '只读 · 代码索引',
    limits: '基于索引与路径匹配推荐测试，不直接执行测试。',
  },
  read_artifact: {
    purpose: '读取任务或工作流产物正文',
    permission: '只读 · 产物存储',
    limits: '受会话作用域与单次读取字节上限约束。',
  },
  edit: {
    purpose: '按精确替换修改现有文件',
    permission: '写入 · 需写文件权限（按策略可能需审批）',
    limits: '要求目标片段唯一匹配，受工作区写入边界约束。',
  },
  write: {
    purpose: '创建或覆写工作区文件',
    permission: '写入 · 需写文件权限（按策略可能需审批）',
    limits: '仅限工作区允许路径，受单次写入大小上限约束。',
  },
  promote_sandbox_changes: {
    purpose: '将沙箱修改同步回工作区',
    permission: '写入 · 沙箱提升（按策略需审批）',
    limits: '仅在启用原生沙箱隔离时可用。',
  },
  bash: {
    purpose: '在终端中执行 Shell 命令',
    permission: '执行命令 · 受权限策略与沙箱/审批约束',
    limits: '受命令超时、输出截断及当前会话执行权限策略约束。',
  },
  run_command: {
    purpose: '执行终端命令',
    permission: '执行命令 · 受权限策略与沙箱/审批约束',
    limits: '受命令超时、输出截断及当前会话执行权限策略约束。',
  },
  run_skill_script: {
    purpose: '运行已绑定 Skill 中的脚本',
    permission: '执行脚本 · 受冻结约束与权限策略控制',
    limits: '仅限已授权 Skill 脚本，受超时与隔离策略约束。',
  },
  computer_action: {
    purpose: '执行桌面点击与输入操作',
    permission: '高权限桌面操作 · 需开启与审批',
    limits: '需启用桌面控制并遵守当前会话授权与审批边界。',
  },
  computer_observe: {
    purpose: '获取桌面屏幕与窗口状态',
    permission: '只读外部观测 · 需桌面观察权限',
    limits: '仅采集屏幕信息，不执行桌面操作，受权限策略控制。',
  },
  update_configuration: {
    purpose: '调整工作区或运行配置',
    permission: '配置修改 · 受策略与审批约束',
    limits: '仅修改受支持的结构化配置项。',
  },
  manage_preferences: {
    purpose: '查询或更新行为偏好记录',
    permission: '偏好修改 · 受策略与审批约束',
    limits: '变更经过校验与修订记录，不直接修改代码文件。',
  },
  workflow_draft: {
    purpose: '生成或修订任务计划草稿',
    permission: '计划写入 · 结构化状态',
    limits: '仅维护计划草稿，不会自动启动工作流执行。',
  },
  workflow_inspect: {
    purpose: '查看工作流运行与节点状态',
    permission: '只读 · 工作流状态',
    limits: '仅读取运行投影与节点摘要。',
  },
  workflow_start: {
    purpose: '启动已确认的任务计划或工作流',
    permission: '状态变更 · 需显式启动',
    limits: '受计划校验与运行预算上限约束。',
  },
  workflow_control: {
    purpose: '暂停、恢复、取消或调整运行中工作流',
    permission: '运行控制 · 结构化状态变更',
    limits: '仅作用于受控运行边界，受状态与行版本校验约束。',
  },
  submit_node_result: {
    purpose: '提交当前工作流节点执行结果',
    permission: '节点结果提交 · 结构化写入',
    limits: '仅限工作流节点执行上下文中使用。',
  },
}

function toolPresentation(tool: ToolCatalogWire): ToolPresentation {
  const known = TOOL_PRESENTATIONS[tool.name]
  if (known) return known
  const hasCjk = /[\u4e00-\u9fff]/.test(tool.description)
  const shortDesc = hasCjk ? tool.description.split(/[。；;\n]/)[0]?.trim() : ''
  return {
    purpose: shortDesc || '扩展能力工具（查看完整定义）',
    permission: '权限要求见完整定义与当前会话策略',
    limits: '实际可用性与审批要求取决于当前会话权限策略（可输入 /grant 查看）。',
  }
}

export function WorkspaceToolsPage({
  client,
  workspaceId,
  section,
  item,
  connected,
  backLabel,
  onChanged,
  onNavigate,
  onBack,
  registerGuard,
}: {
  client: ApiClient
  workspaceId?: string | null
  section: ToolsSection
  item?: string
  connected: boolean
  backLabel?: string
  onChanged?: () => void
  onNavigate: (section: ToolsSection) => void
  onBack: () => void
  registerGuard?: (guard: DirtyGuard) => () => void
}) {
  const hasWorkspace = Boolean(workspaceId)
  const [scope, setScope] = useState<Scope>(hasWorkspace ? 'workspace' : 'global')
  useEffect(() => {
    if (!hasWorkspace && scope === 'workspace') setScope('global')
  }, [hasWorkspace, scope])
  const { mutate, retryOriginal, awaitingRetry, busy, message, refresh, reload } = useManagementMutate(client, connected, onChanged)
  const workspaceName = useWorkspaceName(client, workspaceId ?? null)
  const effectiveScope: Scope = hasWorkspace ? scope : 'global'
  const scopeLabel =
    section === 'catalog'
      ? '全局与当前 Core 环境'
      : effectiveScope === 'workspace'
        ? `当前项目 · ${workspaceName}`
        : '全局安装'
  const scopeKind = section === 'catalog' || effectiveScope === 'global' ? 'global' : 'workspace'

  return (
    <PageScaffold
      title="技能与 MCP 工具"
      scopeLabel={scopeLabel}
      scopeKind={scopeKind}
      backLabel={backLabel}
      onBack={onBack}
      tabs={(Object.keys(SECTION_LABELS) as ToolsSection[]).map(key => ({
        id: key,
        label: SECTION_LABELS[key],
        active: key === section,
        onSelect: () => onNavigate(key),
      }))}
    >
      <div className="asset-page">
        {section === 'catalog' ? (
          <ToolCatalog key={workspaceId ?? 'global'} client={client} />
        ) : (
          <>
            <div className="flex flex-wrap items-center gap-3 text-xs">
              <div className="pp-filter" role="group" aria-label="查看范围">
                <button
                  type="button"
                  className={buttonClass}
                  aria-pressed={effectiveScope === 'workspace'}
                  disabled={!hasWorkspace}
                  title={hasWorkspace ? `仅应用于当前项目 ${workspaceName}` : '请先选择工作区后再查看项目范围'}
                  onClick={() => setScope('workspace')}
                >
                  本项目
                </button>
                <button
                  type="button"
                  className={buttonClass}
                  aria-pressed={effectiveScope === 'global'}
                  onClick={() => setScope('global')}
                >
                  全局安装
                </button>
              </div>
              <button type="button" className={buttonClass} disabled={busy} onClick={reload}>刷新</button>
              {awaitingRetry && <button type="button" className="pp-button" disabled={busy || !connected} onClick={() => void retryOriginal()}>重试原操作</button>}
              {!connected && <span role="status">连接中断，恢复后可编辑。</span>}
              <span role="status" className="text-secondary">{message}</span>
            </div>
            <div className="min-h-0 flex-1">
              {section === 'skills'
                ? <SkillManager key={`${workspaceId ?? ''}:${effectiveScope}`} client={client} scope={effectiveScope} refresh={refresh} writesBlocked={busy || awaitingRetry || !connected} mutate={mutate} item={item} registerGuard={registerGuard} />
                : <McpManager key={`${workspaceId ?? ''}:${effectiveScope}`} client={client} scope={effectiveScope} refresh={refresh} item={item} registerGuard={registerGuard} />}
            </div>
          </>
        )}
      </div>
    </PageScaffold>
  )
}

function ToolCatalog({ client }: { client: ApiClient }) {
  const [tools, setTools] = useState<ToolCatalogWire[] | null>(null)
  const [failed, setFailed] = useState(false)
  const [revision, setRevision] = useState(0)
  const [query, setQuery] = useState('')
  useEffect(() => {
    let active = true
    setFailed(false)
    setTools(null)
    client.toolCatalog().then(
      result => { if (active) setTools(result.tools) },
      () => { if (active) setFailed(true) },
    )
    return () => { active = false }
  }, [client, revision])
  const trimmedQuery = query.trim().toLowerCase()
  const matches = tools?.filter(tool => {
    if (!trimmedQuery) return true
    const info = toolPresentation(tool)
    return [tool.name, tool.description, info.purpose, info.permission, info.limits]
      .join(' ')
      .toLowerCase()
      .includes(trimmedQuery)
  })
  return (
    <>
      <div className="flex flex-wrap items-center gap-2">
        <input
          type="search"
          aria-label="搜索工具"
          placeholder="搜索工具名称、中文用途或英文描述"
          className="pp-input min-w-0 flex-1"
          value={query}
          onChange={event => setQuery(event.target.value)}
        />
        <button type="button" className={buttonClass} onClick={() => setRevision(value => value + 1)}>
          {failed ? '重试' : '刷新'}
        </button>
      </div>
      <p className="pp-hint" role="status">
        {failed ? '工具目录加载失败' : !tools ? '正在加载工具…' : !tools.length ? '暂无工具'
          : !matches?.length ? '没有匹配的工具' : `共 ${tools.length} 个工具（显示 ${matches.length} 个）`}
        。实际可用范围取决于当前会话权限策略，可在聊天中输入 /grant 查看。
      </p>
      <ul className="min-h-0 flex-1 overflow-auto space-y-2" aria-label="工具目录">
        {matches?.map(tool => {
          const info = toolPresentation(tool)
          return (
            <li key={tool.name} className="rounded-lg border border-subtle bg-base px-3 py-2 break-words">
              <div className="flex flex-wrap items-baseline justify-between gap-x-2 gap-y-0.5">
                <span className="text-sm font-medium text-primary">{info.purpose}</span>
                <code className="rounded bg-raised px-1.5 py-0.5 font-mono text-xs text-secondary">{tool.name}</code>
              </div>
              <p className="mt-0.5 truncate text-xs text-secondary" title={info.permission}>{info.permission}</p>
              <details className="mt-1 text-xs text-secondary">
                <summary className="cursor-pointer select-none text-accent">完整定义与限制</summary>
                <div className="mt-1.5 space-y-1.5 border-t border-subtle pt-1.5">
                  <p>权限与限制：{info.permission}。{info.limits}</p>
                  <div>
                    <p className="font-medium text-primary">原始英文定义与说明</p>
                    <p className="mt-0.5 whitespace-pre-wrap leading-5 text-secondary">{tool.description}</p>
                  </div>
                </div>
              </details>
            </li>
          )
        })}
      </ul>
    </>
  )
}
