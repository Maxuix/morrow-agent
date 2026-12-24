import type { ChatCommand } from '../ChatComposer'
import { assetCommandEntries, resolveAssetCommand } from '../knowledgeCommands'
import { chatOperationEntries } from './chatOperations'

const navigationNames = new Set(assetCommandEntries
  .filter(entry => resolveAssetCommand(entry.name)?.kind === 'navigate')
  .map(entry => entry.name))

const catalog: ChatCommand[] = [
  ...assetCommandEntries.filter(entry => entry.shortcut),
  { name: '/use-workflow', label: '在对话中运行已发布模板' },
  { name: '/workflow', aliases: ['/plan'], acceptsArguments: true, requiresArguments: true, label: '生成工作流计划' },
  { name: '/plan', aliasOf: '/workflow', acceptsArguments: true, requiresArguments: true, label: '生成工作流计划（/workflow 别名）' },
  { name: '/grant', label: '打开输入栏权限与授权' },
  { name: '/new', label: '新建对话' },
  { name: '/status', label: '会话与队列状态' },
  { name: '/recovery', label: '在对话底部检查恢复状态' },
  { name: '/recovery show', label: '在对话底部检查恢复状态' },
  { name: '/exit', label: '离开对话提示' },
  { name: '/accept', label: '接受所选任务结果' },
  ...chatOperationEntries,
  ...assetCommandEntries.filter(entry => !entry.shortcut),
]

export function composerCommands(options: {
  draft: boolean
  planning: boolean
  routing: boolean
  locked: boolean
  acceptanceReason?: string
  hasTask?: boolean
  setupRequired?: boolean
}): ChatCommand[] {
  function reason(command: ChatCommand) {
    if (command.requiresArguments) {
      if (!options.planning) return '未启用工作流规划'
      if (options.setupRequired) return '请先配置可用模型和权限'
    }
    if (command.name === '/use-workflow' && !options.routing) return '未启用工作流选择'
    if (options.locked) return '请先处理当前请求'
    if (options.draft) {
      if (command.name === '/new') return '已在新建对话中'
      if (command.requiresArguments || command.name === '/use-workflow' || command.name === '/grant') return
      if (!navigationNames.has(command.name)) return '发送首条消息后可用'
    }
    if (command.name === '/accept' || command.name === '/task accept') return options.acceptanceReason
    if (!options.hasTask && ['/task cancel', '/task abandon', '/task resume'].includes(command.name)) {
      return '当前对话没有可操作的任务'
    }
  }
  return catalog.map(command => {
    const disabledReason = reason(command)
    return disabledReason ? { ...command, disabled: true, disabledReason } : command
  })
}
