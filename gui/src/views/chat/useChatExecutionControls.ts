import { useRef } from 'react'
import type { ApiClient } from '../../api/client'
import type { ChatQueue, ExecutionItem, WorkflowRunAction } from '../../api/chat'
import type { GuiPauseRequest } from '../../api/contracts'
import { commandId } from '../lib/editor'
import { executionControlTarget, guiPauseRequestBody } from '../lib/execution'

export function useChatExecutionControls({
  client, workspace, sessionId, queue, controlledExecution,
  action, refresh, setNotice, setError, onPauseTurn,
}: {
  client: ApiClient
  workspace: string
  sessionId: string
  queue: ChatQueue | undefined
  controlledExecution: ExecutionItem | null
  action: (fn: () => Promise<unknown>) => Promise<void>
  refresh: () => Promise<unknown>
  setNotice: (message: string) => void
  setError: (message: string) => void
  onPauseTurn?: (workspace: string, session: string, request: GuiPauseRequest) => Promise<unknown>
}) {
  const runControlInFlight = useRef(false)
  const control = (kind: 'stop' | 'continue_queue', executionTarget = controlledExecution) => {
    if (!queue) return
    void action(() => client.chatControl(workspace, sessionId, {
      command_id: commandId(kind),
      action: kind,
      expected_revision: queue.revision,
      ...(kind === 'stop' ? {target_agent_run_id: executionTarget?.agent_run_id ?? queue.active_agent_run_id} : {}),
    }))
    if (kind === 'stop') setNotice('正在停止…')
  }
  const runControl = async (
    target: Pick<ExecutionItem, 'workflow_run_id' | 'row_version' | 'control_channel'>,
    kind: WorkflowRunAction,
  ) => {
    if (runControlInFlight.current) return
    const {workflow_run_id: id, row_version: version} = target
    if (!id || version === undefined) {
      setError('无法核对当前运行版本，正在刷新。')
      void refresh()
      return
    }
    runControlInFlight.current = true
    const key = commandId(kind)
    try {
      await action(async () => {
        if (target.control_channel === 'workflow_run') {
          const legacy = {pause: client.pauseRun, resume: client.resumeRun, cancel: client.cancelRun}
          await legacy[kind].call(client, id, key, version)
        } else {
          await client.controlWorkflowRun(workspace, sessionId, {
            workflow_run_id: id, row_version: version,
          }, kind, key)
        }
        setNotice({pause:'正在暂停…', resume:'继续执行同一工作流', cancel:'正在取消工作流…'}[kind])
      })
    } finally {
      runControlInFlight.current = false
    }
  }
  const execute = (kind: 'stop' | 'pause' | 'resume', item = controlledExecution) => {
    const target = executionControlTarget(item, kind)
    if (!target) return
    if (target.kind === 'workflow') {
      void runControl(item!, kind === 'stop' ? 'cancel' : kind)
      return
    }
    if (target.kind === 'planning') {
      void action(() => client.taskPlanCancel(workspace, sessionId, target.operationId))
      setNotice('正在取消生成…')
      return
    }
    if (kind === 'stop') control('stop', item)
    else if (kind === 'resume') control('continue_queue')
    else if (onPauseTurn) {
      const request = guiPauseRequestBody({commandId: commandId('pause'), sessionId})
      void action(() => onPauseTurn(workspace, sessionId, request))
      setNotice('正在暂停…')
    }
  }

  return {
    control, runControl,
    stopExecution: (item?: ExecutionItem | null) => execute('stop', item),
    pauseExecution: (item?: ExecutionItem | null) => execute('pause', item),
    resumeExecution: (item?: ExecutionItem | null) => execute('resume', item),
  }
}
