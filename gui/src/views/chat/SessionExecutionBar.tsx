import type { ExecutionItem } from '../../api/chat'
import { executionControlKey, executionControlLabel, executionControls } from '../lib/execution'

export function SessionExecutionBar({items, onStop, onPause, onResume, canPauseChat}: {
  items: ExecutionItem[]
  canPauseChat: boolean
  onStop: (item: ExecutionItem) => void
  onPause: (item: ExecutionItem) => void
  onResume: (item: ExecutionItem) => void
}) {
  return <div className="flex flex-col gap-1 px-3 text-xs" role="group" aria-label="执行操作">
    {items.map(item => {
      const label = executionControlLabel(item)
      const {primary, cancel} = executionControls(item)
      return <div className="flex flex-wrap items-center gap-2" key={executionControlKey(item)}>
        <span>{label}{item.workflow_run_id && ` · ${item.workflow_run_id.slice(-8)}`}</span>
        {primary && <button type="button" className="editor-button" disabled={primary.settling || (item.owner === 'chat' && primary.kind === 'pause' && !canPauseChat)}
          onClick={() => (primary.kind === 'pause' ? onPause : onResume)(item)}>{primary.label}</button>}
        {cancel.settling && <span role="status">正在停止…</span>}
        {cancel.available && <button type="button" className="editor-button" onClick={() => onStop(item)}>
          {item.owner === 'planning' ? '取消生成' : '停止'}
        </button>}
      </div>
    })}
  </div>
}
