import { useMemo, useState } from 'react'
import { buttonClass } from '../management/styles'

type DiffLine = {text: string; kind: 'header' | 'context' | 'remove' | 'add' | 'marker'; before?: number; after?: number}
type SplitRow = {header: string} | {left?: DiffLine; right?: DiffLine}

function parseDiff(value: string): DiffLine[] {
  let before = 0, after = 0, remainingBefore = 0, remainingAfter = 0, seenHunk = false
  const parsed: DiffLine[] = []
  for (const text of value.replace(/\n$/, '').split('\n')) {
    const hunk = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/.exec(text)
    if (hunk) {
      seenHunk = true
      before = Number(hunk[1])
      remainingBefore = Number(hunk[2] ?? 1)
      after = Number(hunk[3])
      remainingAfter = Number(hunk[4] ?? 1)
      parsed.push({text, kind: 'header'})
    } else if (text.startsWith('\\ ')) {
      parsed.push({text, kind: 'marker'})
    } else if (remainingBefore > 0 || remainingAfter > 0) {
      if (text[0] === '-' && remainingBefore > 0) {
        remainingBefore -= 1
        parsed.push({text, kind: 'remove', before: before++})
        continue
      }
      if (text[0] === '+' && remainingAfter > 0) {
        remainingAfter -= 1
        parsed.push({text, kind: 'add', after: after++})
        continue
      }
      if (text[0] === ' ' && remainingBefore > 0 && remainingAfter > 0) {
        remainingBefore -= 1
        remainingAfter -= 1
        parsed.push({text, kind: 'context', before: before++, after: after++})
        continue
      }
      parsed.push({text, kind: 'header'})
    } else {
      // 文件名已在差异上方展示，省略首屏重复的 --- a/ 与 +++ b/ 头部行以留出正文视野。
      if (!seenHunk && (text.startsWith('--- ') || text.startsWith('+++ '))) continue
      parsed.push({text, kind: 'header'})
    }
  }
  return parsed
}

function alignChanges(lines: DiffLine[]): SplitRow[] {
  const rows: SplitRow[] = []
  let left: DiffLine[] = [], right: DiffLine[] = []
  const flush = () => {
    for (let index = 0; index < Math.max(left.length, right.length); index += 1) {
      rows.push({left: left[index], right: right[index]})
    }
    left = []; right = []
  }
  for (const line of lines) {
    if (line.kind === 'remove') left.push(line)
    else if (line.kind === 'add') right.push(line)
    else if (line.kind === 'marker' && (left.length || right.length)) {
      const side = right.length ? right : left
      const last = side[side.length - 1]
      side[side.length - 1] = {...last, text: last.text + '\n' + line.text}
    } else {
      flush()
      rows.push(line.kind === 'context' ? {left: line, right: line} : {header: line.text})
    }
  }
  flush()
  return rows
}

function lineColor(line?: DiffLine) {
  if (line?.kind === 'add') return 'color-mix(in srgb, var(--status-completed) 12%, transparent)'
  if (line?.kind === 'remove') return 'color-mix(in srgb, var(--status-failed) 12%, transparent)'
  return undefined
}

function DiffCell({line, side}: {line?: DiffLine; side: 'before' | 'after'}) {
  return <pre className="flex min-w-0 gap-2 whitespace-pre-wrap break-all px-2" style={{backgroundColor: lineColor(line)}}>
    <span className="shrink-0 text-secondary">{line?.[side]}</span><span>{line?.text ?? ' '}</span>
  </pre>
}

export function Diff({value, preview = false, defaultSplit = false}: {value: string; preview?: boolean; defaultSplit?: boolean}) {
  const [preferredMode, setMode] = useState<'unified' | 'split' | null>(null)
  const mode = preferredMode ?? (defaultSplit ? 'split' : 'unified')
  const lines = useMemo(() => parseDiff(value), [value])
  return <div className="min-w-0 rounded-lg border border-subtle bg-base">
    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-subtle px-2 py-1" aria-label="差异显示方式">
      <span className="text-xs text-secondary">{preview ? '恢复前后对照' : '历史差异'}</span>
      <div className="flex flex-wrap gap-1.5">
        <button type="button" className={buttonClass} aria-pressed={mode === 'split'} onClick={() => setMode('split')}>两侧对照</button>
        <button type="button" className={buttonClass} aria-pressed={mode === 'unified'} onClick={() => setMode('unified')}>统一 Diff</button>
      </div>
    </div>
    {mode === 'split' && <div className="grid grid-cols-2 gap-2 border-b border-subtle px-2 py-1 text-xs"><span>{preview ? '当前 C' : '修改前 A'}</span><span>{preview ? '恢复结果 D' : '修改后 B'}</span></div>}
    <div className="max-h-96 overflow-auto font-mono text-xs leading-relaxed" aria-label={preview ? '恢复结果差异' : '历史版本差异'}>
      {mode === 'unified'
        ? lines.map((line, index) => <pre key={index} className="whitespace-pre-wrap break-all px-2" style={{backgroundColor: lineColor(line)}}>{line.text || ' '}</pre>)
        : alignChanges(lines).map((row, index) => 'header' in row
          ? <pre key={index} className="whitespace-pre-wrap break-all px-2">{row.header || ' '}</pre>
          : <div key={index} className="grid grid-cols-2"><DiffCell line={row.left} side="before"/><DiffCell line={row.right} side="after"/></div>)}
    </div>
  </div>
}
