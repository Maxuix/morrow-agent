// @vitest-environment jsdom
import { useState } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { ApiClient } from '../../api/client'
import type { Theme } from '../../state/theme'
import { AppearanceSection } from './AppearanceSection'
import { DiagnosticsSection } from './DiagnosticsSection'

function json(data: unknown, status = 200) {
  return new Response(JSON.stringify(data), { status, headers: { 'content-type': 'application/json' } })
}

describe('08.3 AppearanceSection and 08.4 DiagnosticsSection regression', () => {
  let container: HTMLDivElement
  let root: Root

  beforeEach(() => {
    container = document.createElement('div')
    document.body.appendChild(container)
    root = createRoot(container)
  })

  afterEach(() => {
    act(() => root.unmount())
    container.remove()
  })

  it('08.3: switches themes with arrow keys, keeps focus, avoids duplicate path, and shows non-color active state', async () => {
    const user = userEvent.setup()
    function Harness() {
      const [theme, setTheme] = useState<Theme>('system')
      const [draft, setDraft] = useState('保留草稿')
      return (
        <div>
          <input aria-label="现有草稿" value={draft} onChange={e => setDraft(e.target.value)} />
          <AppearanceSection theme={theme} onThemeChange={setTheme} />
        </div>
      )
    }
    await act(async () => { root.render(<Harness />) })

    expect(screen.queryByText('设置 / 外观')).toBeNull()
    expect(screen.getByText('当前已选：跟随系统')).toBeDefined()

    const systemBtn = screen.getByRole('button', { name: '跟随系统' })
    const lightBtn = screen.getByRole('button', { name: '浅色' })
    const darkBtn = screen.getByRole('button', { name: '深色' })

    expect(systemBtn.textContent).toContain('✓')
    systemBtn.focus()
    await user.keyboard('{ArrowRight}')
    expect(document.activeElement).toBe(lightBtn)
    expect(lightBtn.getAttribute('aria-pressed')).toBe('true')
    expect(screen.getByText('当前已选：浅色')).toBeDefined()

    await user.keyboard('{ArrowRight}')
    expect(document.activeElement).toBe(darkBtn)
    expect(darkBtn.getAttribute('aria-pressed')).toBe('true')
    expect(screen.getByText('当前已选：深色')).toBeDefined()
    expect((screen.getByLabelText('现有草稿') as HTMLInputElement).value).toBe('保留草稿')
  })

  it('08.4: keeps read-only health first, shows full data-root scope, does not run cleanup on preview, and blocks expired preview', async () => {
    const user = userEvent.setup()
    const actions: Record<string, unknown>[] = []
    let previewExpired = false
    let blockers: string[] = []
    const api = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (input, init) => {
        const url = String(input)
        if (url.includes('/v1/state/status')) {
          return json({ scope: 'data_root', maintaining: false, blockers, backups: [], next_cursor: null })
        }
        if (url.includes('/v1/state-actions')) {
          const body = JSON.parse(String(init?.body)) as Record<string, unknown>
          actions.push(body)
          return json({ command_id: `job_${actions.length}` })
        }
        if (url.includes('/v1/state-jobs/')) {
          const idx = Number(url.split('job_')[1] ?? '1') - 1
          const actionName = actions[idx]?.action
          if (actionName === 'cleanup_preview') {
            return json({
              status: 'succeeded',
              action: 'cleanup_preview',
              result: { preview_digest: `digest_${idx + 1}`, candidate_files: 3, ...(previewExpired ? { expired: true } : {}) },
            })
          }
          return json({ status: 'succeeded', action: String(actionName ?? 'cleanup'), message: '已隔离 3 项' })
        }
        return json({})
      },
    })

    await act(async () => {
      root.render(<DiagnosticsSection client={api} connection="live" />)
    })

    await waitFor(() => screen.getByText('未在维护'))
    expect(screen.getByText(/连接正常仅代表通信可用，不代表可直接清理或备份/)).toBeDefined()
    expect(screen.getAllByText(/影响此服务下的所有工作区/).length).toBeGreaterThanOrEqual(2)

    // Preview does NOT run cleanup, and lists target, summary, and recoverability.
    await user.click(screen.getByRole('button', { name: '预览孤立文件清理' }))
    await waitFor(() => screen.getByText(/candidate_files: 3/))
    expect(actions.map(a => a.action)).toEqual(['cleanup_preview'])
    expect(screen.getByText(/先移入可恢复隔离区/)).toBeDefined()

    // Refreshing status expires the prior preview so it cannot be confirmed.
    await user.click(screen.getByRole('button', { name: '刷新维护状态' }))
    expect(screen.getByText(/旧预览已失效，请重新预览/)).toBeDefined()
    expect((screen.getByRole('button', { name: '按预览清理' }) as HTMLButtonElement).disabled).toBe(true)

    // Re-preview works and confirmation displays scope/target/recoverability before execution.
    await user.click(screen.getByRole('button', { name: '预览孤立文件清理' }))
    await waitFor(() => expect((screen.getByRole('button', { name: '按预览清理' }) as HTMLButtonElement).disabled).toBe(false))
    await user.click(screen.getByRole('button', { name: '按预览清理' }))
    const dialog = screen.getByRole('dialog', { name: '确认维护操作' })
    expect(dialog.textContent).toContain('影响此服务下的所有工作区')
    expect(dialog.textContent).toContain('当前服务数据根下无权威引用的孤立文件')
    expect(dialog.textContent).toContain('仅移入可恢复隔离区')

    // Cancel closes dialog without calling cleanup.
    await user.click(screen.getByRole('button', { name: '返回检查' }))
    expect(actions.map(a => a.action)).toEqual(['cleanup_preview', 'cleanup_preview'])

    // Even a server-marked expired preview cannot be confirmed.
    previewExpired = true
    blockers = []
    await user.click(screen.getByRole('button', { name: '预览孤立文件清理' }))
    await waitFor(() => screen.getByText(/预览已过期，请重新预览/))
    expect((screen.getByRole('button', { name: '按预览清理' }) as HTMLButtonElement).disabled).toBe(true)
  })

  it('41-09: renders real state/events fields, keeps job/health/verify distinct, and labels eviction/reasons', async () => {
    const user = userEvent.setup()
    let mode: 'verify_fail' | 'doctor_repair' | 'evicted' | 'preview_changed' = 'verify_fail'
    const api = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (input) => {
        const url = String(input)
        if (url.includes('/v1/state/status')) {
          return json({ scope: 'data-root', maintaining: false, blockers: [], backups: ['b1.bundle'], next_cursor: null })
        }
        if (url.includes('/v1/state/events')) {
          const after = Number(new URL(url, 'http://local').searchParams.get('after') ?? '0')
          if (after === 0) {
            return json({
              events: [{ cursor: 41, event_type: 'task.created', aggregate_kind: 'task_run', aggregate_id: 'trun_1234567890', created_at: '2026-12-20T10:00:00Z' }],
              next_cursor: '41',
            })
          }
          return json({
            events: [{ cursor: 42, event_type: 'artifact.published', aggregate_kind: 'artifact', aggregate_id: 'art_abcdef1234', created_at: '2026-12-20T10:01:00Z' }],
            next_cursor: null,
          })
        }
        if (url.includes('/v1/state-actions')) {
          return json({ command_id: `cmd_${mode}` })
        }
        if (url.includes('/v1/state-jobs/')) {
          if (mode === 'verify_fail') {
            return json({ status: 'completed', action: 'verify', result: { ok: false, reasons: ['database_schema_incomplete'] } })
          }
          if (mode === 'doctor_repair') {
            return json({ status: 'completed', action: 'doctor', result: { health: 'needs_repair' } })
          }
          if (mode === 'evicted') {
            return json({ status: 'interrupted', reason: 'job_result_unavailable', action: 'backup', message: '该维护请求已被接纳，但内存中的执行结果已不可用；请检查原备份包及校验结果' })
          }
          return json({ status: 'failed', action: 'cleanup', error: 'preview_changed', message: '清理对象或引用已变化，请重新预览' })
        }
        return json({})
      },
    })

    await act(async () => { root.render(<DiagnosticsSection client={api} connection="live" />) })
    await waitFor(() => screen.getByText('b1.bundle'))

    // Verify completed + ok=false stay distinct and reason code maps to readable text.
    await user.click(screen.getByRole('button', { name: 'b1.bundle' }))
    await user.click(screen.getByRole('button', { name: '校验备份' }))
    await waitFor(() => screen.getByText('校验结果：未通过'))
    expect(screen.getByText('作业：verify · 已完成')).toBeDefined()
    expect(screen.getByText(/数据库结构不完整/)).toBeDefined()

    // Doctor health renders independently.
    mode = 'doctor_repair'
    await user.click(screen.getByRole('button', { name: '运行状态诊断' }))
    await waitFor(() => screen.getByText('诊断健康：需修复'))

    // Evicted receipt does not falsely say Core restarted.
    mode = 'evicted'
    await user.click(screen.getByText('高级诊断'))
    const reqInput = screen.getByLabelText('维护请求编号')
    await user.clear(reqInput)
    await user.type(reqInput, 'cmd_evicted')
    await user.click(screen.getByRole('button', { name: '核对请求' }))
    await waitFor(() => screen.getByText('原因：结果缓存已不可用'))
    expect(screen.queryByText(/Core 已重启/)).toBeNull()

    // Real events schema renders event_type, cursor, timestamp, and paginates by cursor.
    await user.click(screen.getByRole('button', { name: '读取事件' }))
    await waitFor(() => screen.getByText(/#41 · task\.created · task_run:34567890 · 2026-12-20 10:00:00/))
    expect(screen.queryByText('事件 1')).toBeNull()
    await user.click(screen.getByRole('button', { name: '下一页事件' }))
    await waitFor(() => screen.getByText(/#42 · artifact\.published · artifact:cdef1234 · 2026-12-20 10:01:00/))
  })

  it('R3: shows ZIP permissions guidance near download and preserves unconfirmed/failed/no-download states', async () => {
    const user = userEvent.setup()
    let backupResult: Record<string, unknown> = {
      bundle_name: 'ok.bundle',
      integrity_ok: true,
      download: 'ok.zip',
      download_status: 'ready',
    }
    let downloadCalls = 0
    let jobSeq = 0
    const origCreate = URL.createObjectURL
    const origRevoke = URL.revokeObjectURL
    URL.createObjectURL = () => 'blob:mock'
    URL.revokeObjectURL = () => {}
    const api = new ApiClient({
      baseUrl: '',
      token: '',
      fetchImpl: async (input) => {
        const url = String(input)
        if (url.includes('/v1/state/status')) {
          return json({ scope: 'data-root', maintaining: false, blockers: [], backups: ['ok.bundle'], next_cursor: null })
        }
        if (url.includes('/v1/state-actions')) {
          jobSeq += 1
          return json({ command_id: `cmd_backup_${jobSeq}` })
        }
        if (url.includes('/v1/state-jobs/')) {
          return json({ status: 'completed', action: 'backup', result: backupResult })
        }
        if (url.includes('/v1/state-downloads/')) {
          downloadCalls += 1
          return new Response(new Uint8Array([80, 75, 5, 6]), {
            status: 200,
            headers: { 'content-type': 'application/zip' },
          })
        }
        return json({})
      },
    })

    try {
      await act(async () => { root.render(<DiagnosticsSection client={api} connection="live" />) })
      await waitFor(() => screen.getByText('ok.bundle'))

      // Ready download shows hint distinguishing verified bundle vs extracted state.
      await user.click(screen.getByRole('button', { name: '创建完整备份' }))
      await user.click(screen.getByRole('button', { name: '确认维护操作' }))
      const dlButton = await waitFor(() => screen.getByRole('button', { name: '下载已校验备份 ZIP' }))
      const hint = screen.getByText(/优先保留完整 \.bundle 目录/)
      expect(hint.textContent).toContain('Unix 执行权限')
      expect(hint.textContent).toContain('原包已校验，不代表解压后的文件状态已核实')
      expect(hint.textContent).toContain('morrow state verify-backup')
      expect(hint.textContent).toContain('不会自动批量赋予执行位')
      dlButton.focus()
      expect(document.activeElement).toBe(dlButton)
      await user.keyboard('{Enter}')
      await waitFor(() => expect(downloadCalls).toBe(1))

      // Unconfirmed download keeps warning and download hint.
      backupResult = {
        bundle_name: 'unc.bundle',
        integrity_ok: true,
        download: 'unc.zip',
        download_status: 'unconfirmed',
      }
      await user.click(screen.getByRole('button', { name: '创建完整备份' }))
      await user.click(screen.getByRole('button', { name: '确认维护操作' }))
      await waitFor(() => screen.getByText('下载包已生成但持久性未确认，请先校验备份。'))
      expect(screen.getByRole('button', { name: '下载已校验备份 ZIP' })).toBeDefined()
      expect(screen.getByText(/优先保留完整 \.bundle 目录/)).toBeDefined()

      // Failed archive hides download button and ZIP hint while retaining bundle notice.
      backupResult = {
        bundle_name: 'fail.bundle',
        integrity_ok: true,
        download: 'fail.zip',
        download_status: 'failed',
        download_error: 'archive_failed',
      }
      await user.click(screen.getByRole('button', { name: '创建完整备份' }))
      await user.click(screen.getByRole('button', { name: '确认维护操作' }))
      await waitFor(() => screen.getByText(/下载包生成失败（下载包生成失败），原备份目录仍保留。/))
      expect(screen.queryByRole('button', { name: '下载已校验备份 ZIP' })).toBeNull()
      expect(screen.queryByText(/优先保留完整 \.bundle 目录/)).toBeNull()

      // No download URL hides both download button and ZIP hint.
      backupResult = {
        bundle_name: 'nodl.bundle',
        integrity_ok: true,
        download_status: 'ready',
      }
      await user.click(screen.getByRole('button', { name: '创建完整备份' }))
      await user.click(screen.getByRole('button', { name: '确认维护操作' }))
      await waitFor(() => screen.getByText('作业：backup · 已完成'))
      expect(screen.queryByRole('button', { name: '下载已校验备份 ZIP' })).toBeNull()
      expect(screen.queryByText(/优先保留完整 \.bundle 目录/)).toBeNull()
    } finally {
      URL.createObjectURL = origCreate
      URL.revokeObjectURL = origRevoke
    }
  })
})
