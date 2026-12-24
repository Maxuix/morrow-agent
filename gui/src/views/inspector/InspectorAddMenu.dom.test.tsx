// @vitest-environment jsdom
import { createRoot, type Root } from 'react-dom/client'
import { act, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { InspectorKind } from '../../state/inspector'
import { InspectorAddMenu } from './InspectorAddMenu'

describe('InspectorAddMenu', () => {
  let container: HTMLDivElement
  let root: Root
  let onSelect: ReturnType<typeof vi.fn<(kind: InspectorKind) => void>>

  beforeEach(() => {
    onSelect = vi.fn<(kind: InspectorKind) => void>()
    container = document.createElement('div')
    document.body.appendChild(container)
    root = createRoot(container)
    act(() => {
      root.render(<InspectorAddMenu openKinds={['context', 'workflow']} onSelect={onSelect} />)
    })
  })

  afterEach(() => {
    act(() => {
      root.unmount()
    })
    container.remove()
  })

  const switchButton = () => screen.getByRole('button', { name: '切换面板' })

  it('opens on Enter/Space, focuses active or first item, and groups unopened kinds', async () => {
    const user = userEvent.setup()
    switchButton().focus()
    await user.keyboard('{Enter}')
    expect(screen.getByRole('menu', { name: '切换面板' })).toBeTruthy()
    expect(screen.getByRole('group', { name: '已打开' })).toBeTruthy()
    expect(screen.getByRole('group', { name: '查看结果' })).toBeTruthy()
    expect(screen.getByRole('group', { name: '过程' })).toBeTruthy()
    expect(screen.getByRole('group', { name: '上下文' })).toBeTruthy()
    const items = screen.getAllByRole('menuitem')
    expect(items).toHaveLength(7)
    expect((items[0] as HTMLButtonElement).disabled).toBe(false) // 已打开项可直接跳转
    expect(document.activeElement).toBe(items[0])

    await user.keyboard('{Escape}')
    expect(screen.queryByRole('menu')).toBeNull()

    switchButton().focus()
    await user.keyboard(' ')
    expect(screen.getByRole('menu')).toBeTruthy()
  })

  it('moves with arrow keys across all opened and unopened items and jumps on Enter', async () => {
    const user = userEvent.setup()
    await user.click(switchButton())
    const items = screen.getAllByRole('menuitem')
    expect(items.every(item => !(item as HTMLButtonElement).disabled)).toBe(true)
    await user.keyboard('{ArrowDown}')
    expect(document.activeElement).toBe(items[1]) // 计划与工作流（已打开）
    await user.keyboard('{End}')
    expect(document.activeElement).toBe(items[6]) // 学习审阅（上下文分组）
    await user.keyboard('{ArrowDown}') // 环绕回首项
    expect(document.activeElement).toBe(items[0])
    await user.keyboard('{ArrowUp}')
    expect(document.activeElement).toBe(items[6])

    await user.keyboard('{Enter}')
    expect(onSelect).toHaveBeenCalledTimes(1)
    expect(onSelect).toHaveBeenCalledWith('learning')
    expect(screen.queryByRole('menu')).toBeNull()
  })

  it('Escape closes the menu and returns focus to the switch button', async () => {
    const user = userEvent.setup()
    await user.click(switchButton())
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('menu')).toBeNull()
    expect(document.activeElement).toBe(switchButton())
  })

  it('closes on outside pointer press and jumps cleanly when clicking an opened item', async () => {
    const user = userEvent.setup()
    await user.click(switchButton())
    expect(screen.getByRole('menu')).toBeTruthy()
    await user.click(document.body)
    expect(screen.queryByRole('menu')).toBeNull()

    await user.click(switchButton())
    await user.click(screen.getAllByRole('menuitem')[0]) // 上下文（已打开）
    expect(onSelect).toHaveBeenCalledWith('context')
    expect(screen.queryByRole('menu')).toBeNull()
  })

  it('marks active kind, exposes close & shortcut, and keeps all seven items reachable when all are open', async () => {
    const onClose = vi.fn<(kind: InspectorKind) => void>()
    act(() => {
      root.render(<InspectorAddMenu
        openKinds={['context', 'workflow', 'artifacts', 'terminal', 'learning', 'file', 'changes']}
        activeKind="terminal"
        onSelect={onSelect}
        onClose={onClose}
      />)
    })
    const user = userEvent.setup()
    await user.click(switchButton())
    const menu = screen.getByRole('menu')
    expect(menu.textContent).toContain('当前')
    expect(menu.textContent).toMatch(/Ctrl\+Alt\+B|⌥⌘B/)
    const items = screen.getAllByRole('menuitem')
    expect(items).toHaveLength(7)
    for (const item of items) {
      expect((item as HTMLButtonElement).disabled).toBe(false)
    }
    expect(document.activeElement).toBe(items[3]) // terminal (activeKind)
    expect(items[3].getAttribute('aria-current')).toBe('true')

    await user.click(screen.getByRole('button', { name: '关闭上下文' }))
    expect(onClose).toHaveBeenCalledWith('context')
    await user.click(items[0])
    expect(onSelect).toHaveBeenCalledWith('context')
  })
})
