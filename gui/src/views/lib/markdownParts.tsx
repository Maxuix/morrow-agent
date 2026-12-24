import { useEffect, useState, type ReactNode } from 'react'
import type { FileTarget } from '../../state/inspector'
import { parseFileHref } from './inlineLinks'

/** Only http(s)/mailto become real anchors; everything else is inert text. */
export function safeLink(value: string): string | null {
  // No images, active HTML, relative file loads, or protocol-relative URLs.
  if (!/^(https?:\/\/|mailto:)/i.test(value) || /[\u0000-\u0020]/.test(value)) return null
  try {
    const url = new URL(value)
    return ['https:', 'http:', 'mailto:'].includes(url.protocol) ? url.href : null
  } catch {
    return null
  }
}

export function CopyButton({ text, label = '复制' }: { text: string; label?: string }) {
  const [feedback, setFeedback] = useState<{text: string; reset: boolean} | null>(null)
  useEffect(() => {
    if (!feedback?.reset) return
    const timer = window.setTimeout(() => setFeedback(null), 2000)
    return () => window.clearTimeout(timer)
  }, [feedback])
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text)
      setFeedback({text:'已复制', reset:true})
    } catch {
      setFeedback({text:'复制失败，请选择文本复制', reset:false})
    }
  }
  return <button className="editor-button" type="button" onClick={() => void copy()}>
    {feedback?.text ?? label}
  </button>
}

/** 本地文件链接：点击只在右侧面板打开，绝不直接导航。 */
export function FileLink({
  label,
  href,
  onOpenFile,
  currentVersion = false,
  markCurrentFile = false,
}: {
  label: string
  href: string
  onOpenFile?: (target: FileTarget) => void
  /** Historical body: an inline link can only open the current workspace file. */
  currentVersion?: boolean
  /** 结果正文中的文件链接显式提示“查看当前文件”，避免误以为是本次历史差异。 */
  markCurrentFile?: boolean
}) {
  const target = parseFileHref(href)
  if (target === null) return <span>{label}</span>
  if (onOpenFile === undefined) return <code>{label}</code>
  const accessibleLabel = markCurrentFile
    ? label === target.path
      ? `${label}（查看当前工作区文件，非本次历史差异）`
      : `${label}（查看当前文件：${target.path}，非本次历史差异）`
    : currentVersion
      ? label === target.path
        ? `${label}（打开当前工作区版本，历史正文）`
        : `${label}（打开当前工作区版本：${target.path}，历史正文）`
      : label === target.path
        ? `${label}（打开当前工作区文件）`
        : `${label}（打开当前工作区文件 ${target.path}）`
  return (
    <button
      type="button"
      className="chat-file-link"
      aria-label={accessibleLabel}
      title={
        markCurrentFile
          ? `查看当前文件 ${target.path}（非本次历史差异）`
          : currentVersion
            ? `打开当前工作区版本 ${target.path}（历史正文）`
            : `打开当前工作区文件 ${target.path}`
      }
      onClick={() =>
        onOpenFile({
          kind: 'workspace',
          path: target.path,
          ...(target.line !== undefined ? { line: target.line } : {}),
          ...(target.fallbackPath !== undefined ? { fallbackPath: target.fallbackPath } : {}),
        })
      }
    >
      {label}
    </button>
  )
}

/** One rendered node's plain text, for labels and copy actions. */
export function flattenText(value: ReactNode): string {
  if (value === null || value === undefined || typeof value === 'boolean') return ''
  if (typeof value === 'string' || typeof value === 'number') return String(value)
  if (Array.isArray(value)) return value.map(flattenText).join('')
  const element = value as { props?: { children?: ReactNode } }
  return flattenText(element.props?.children)
}
