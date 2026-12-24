import { execFileSync } from 'node:child_process'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'

const SCRIPT = fileURLToPath(new URL('../scripts/check-budget.mjs', import.meta.url))
const JS_TOTAL = 2000 * 1024
const JS_CHUNK = 500 * 1024
const CSS_TOTAL = 120 * 1024

function runBudget(files: Record<string, number>) {
  const dir = mkdtempSync(join(tmpdir(), 'morrow-budget-'))
  try {
    for (const [name, size] of Object.entries(files)) {
      writeFileSync(join(dir, name), Buffer.alloc(size))
    }
    try {
      const stdout = execFileSync(process.execPath, [SCRIPT], {
        env: { ...process.env, MORROW_GUI_DIST: dir },
        encoding: 'utf8',
        stdio: ['ignore', 'pipe', 'pipe'],
      })
      return { status: 0, stdout, stderr: '' }
    } catch (err) {
      const error = err as { status: number; stdout: string; stderr: string }
      return { status: error.status, stdout: error.stdout ?? '', stderr: error.stderr ?? '' }
    }
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
}

describe('check-budget.mjs', () => {
  it('passes at exact JS total, chunk, and CSS thresholds', () => {
    const result = runBudget({
      'a.js': JS_CHUNK,
      'b.js': JS_CHUNK,
      'c.js': JS_CHUNK,
      'd.js': JS_TOTAL - 3 * JS_CHUNK,
      'app.css': CSS_TOTAL,
      'font.woff2': 16,
    })
    expect(result.status).toBe(0)
    expect(result.stdout).toContain('JS headroom: 0 bytes')
    expect(result.stdout).toContain('CSS headroom: 0 bytes')
    expect(result.stdout).toContain('max a.js')
  })

  it('fails when JS total exceeds budget by 1 byte', () => {
    const result = runBudget({
      'a.js': JS_CHUNK,
      'b.js': JS_CHUNK,
      'c.js': JS_CHUNK,
      'd.js': JS_TOTAL - 3 * JS_CHUNK + 1,
    })
    expect(result.status).toBe(1)
    expect(result.stderr).toContain('JS total')
  })

  it('fails when a single JS chunk exceeds 500 KiB by 1 byte', () => {
    const result = runBudget({ 'big.js': JS_CHUNK + 1 })
    expect(result.status).toBe(1)
    expect(result.stderr).toContain('JS chunk big.js')
  })

  it('fails when CSS exceeds budget by 1 byte', () => {
    const result = runBudget({ 'app.css': CSS_TOTAL + 1 })
    expect(result.status).toBe(1)
    expect(result.stderr).toContain('CSS total')
  })

  it('fails when a non-woff2 font asset is present', () => {
    const result = runBudget({ 'legacy.ttf': 16 })
    expect(result.status).toBe(1)
    expect(result.stderr).toContain('non-woff2 font assets: legacy.ttf')
  })
})
