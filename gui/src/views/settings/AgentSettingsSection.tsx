import { useCallback, useEffect, useState } from 'react'
import type { ApiClient } from '../../api/client'
import type { DirtyGuard } from '../../state/navigation'
import type {
  AgentDefinitionViewWire,
  ProviderCatalogWire,
  SkillCatalogWire,
  ToolCatalogWire,
} from '../../api/types'
import { LeaveGuardDialog, useLeaveGuard, useLeavePrompt } from '../management/LeaveGuard'
import { AgentInspector } from '../AgentInspector'
import { AgentPresetsPanel } from '../AgentPresetsPanel'
import { formatAgentPresetDisplay } from '../lib/presets'

const EMPTY_CATALOGS = {
  providers: [] as ProviderCatalogWire[],
  skills: [] as SkillCatalogWire[],
  tools: [] as ToolCatalogWire[],
}

/**
 * One settings surface for preset catalog, project model preferences, copy-as-
 * custom, and AgentDefinition publish / enable / disable / revoke. Browsing
 * issues only GET catalog reads; materializing writes stay on the original
 * commands.
 */
export function AgentSettingsSection({
  client,
  workspaceId,
  workspaceName,
  connection,
  registerGuard,
  onManageTools,
}: {
  client: ApiClient
  workspaceId: string
  workspaceName: string
  connection: string
  registerGuard?: (guard: DirtyGuard) => () => void
  onManageTools?: () => void
}) {
  const [definitions, setDefinitions] = useState<AgentDefinitionViewWire[]>([])
  const [catalogs, setCatalogs] = useState(EMPTY_CATALOGS)
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [pendingSwitchId, setPendingSwitchId] = useState<string | null>(null)
  const [inspectorDirty, setInspectorDirty] = useState(false)
  const [presetsDirty, setPresetsDirty] = useState(false)
  const [message, setMessage] = useState('')
  const dirty = inspectorDirty || presetsDirty
  const { open: guardOpen, confirmLeave, settle } = useLeavePrompt()

  const requestSelect = (nextId: string | null) => {
    if (nextId === selectedId) return
    if (inspectorDirty && nextId !== null) {
      setPendingSwitchId(nextId)
      return
    }
    setSelectedId(nextId)
  }

  const load = useCallback(async (preferredId?: string) => {
    const [nextDefinitions, nextCatalogs] = await Promise.all([
      client.listAgentDefinitions(),
      client.editorCatalogs(),
    ])
    setDefinitions(nextDefinitions)
    setCatalogs({
      providers: nextCatalogs.providers,
      skills: nextCatalogs.skills,
      tools: nextCatalogs.tools,
    })
    setSelectedId(current => preferredId ?? current ?? nextDefinitions[0]?.definition_id ?? null)
  }, [client])

  useEffect(() => {
    setDefinitions([])
    setSelectedId(null)
    setMessage('')
    void load().catch((error: unknown) => {
      setMessage(error instanceof Error ? error.message : '无法读取 Agent 目录')
    })
  }, [load, workspaceId])

  useLeaveGuard(registerGuard, dirty, () => dirty ? confirmLeave() : Promise.resolve(true))

  const selected = definitions.find(item => item.definition_id === selectedId) ?? null

  return (
    <section className="settings-page" aria-label="Agent 预设">
      <div className="settings-content">
        <header className="settings-heading">
          <h2>Agent 预设与定义</h2>
          <p>配置内置预设偏好、创建自定义 Agent，并管理完整定义发布与生命周期。</p>
        </header>
        {message && <p role="alert" className="text-failed">{message}</p>}
        <AgentPresetsPanel
          client={client}
          workspace={workspaceId}
          connection={connection}
          workspaceName={workspaceName}
          onDirtyChange={setPresetsDirty}
          onOpenDefinition={id => requestSelect(id)}
        />
        <div className="settings-section-heading">
          <h3>Agent 定义</h3>
          <span>先选择查看只读详情，再按需进入编辑、发布或启用</span>
        </div>
        <label>当前定义
          <select
            className="editor-input"
            aria-label="当前 Agent 定义"
            value={selectedId ?? ''}
            onChange={event => requestSelect(event.target.value || null)}
          >
            {definitions.length === 0 && <option value="">暂无定义</option>}
            {definitions.map(item => {
              const label = item.origin === 'builtin'
                ? formatAgentPresetDisplay({
                    definition_id: item.definition_id,
                    name: item.source?.name ?? item.definition_id,
                    description: item.source?.description ?? '',
                  }).title
                : (item.source?.name ?? item.definition_id)
              const access = item.source?.access_mode_ceiling === 'read' ? '只读' : '可写'
              const available = item.origin === 'builtin'
                ? '内置'
                : item.revoked
                  ? '已撤销'
                  : item.head?.enabled && item.published_version
                    ? '可用'
                    : '未启用'
              return (
                <option key={item.definition_id} value={item.definition_id}>
                  {label}（{access} · {available}）
                </option>
              )
            })}
          </select>
        </label>
        <AgentInspector
          client={client}
          definitions={definitions}
          selected={selected}
          providers={catalogs.providers}
          skills={catalogs.skills}
          tools={catalogs.tools}
          onRefresh={async definitionId => { await load(definitionId) }}
          onManageTools={onManageTools}
          onDirtyChange={setInspectorDirty}
        />
      </div>
      <LeaveGuardDialog
        open={guardOpen || pendingSwitchId !== null}
        title="Agent 编辑尚未保存"
        description="切换或离开将丢失未保存的定义或自定义表单。已发布版本不受影响。"
        onDiscard={() => {
          if (pendingSwitchId !== null) {
            const next = pendingSwitchId
            setPendingSwitchId(null)
            setInspectorDirty(false)
            setSelectedId(next)
            return
          }
          settle(true)
        }}
        onStay={() => {
          if (pendingSwitchId !== null) {
            setPendingSwitchId(null)
            return
          }
          settle(false)
        }}
      />
    </section>
  )
}
