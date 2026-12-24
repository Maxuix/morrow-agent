import { useState } from 'react'
import { buttonClass } from '../management/styles'

export function FileDownload({name, read, label = '下载交付快照'}: {
  name: string
  read: () => Promise<Blob>
  label?: string
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const save = async () => {
    setBusy(true)
    setError('')
    try {
      const bytes = await read()
      const link = document.createElement('a')
      link.download = name.split('/').pop() || 'download'
      const url = URL.createObjectURL(bytes)
      const revoke = URL.revokeObjectURL.bind(URL)
      link.href = url
      try { link.click() } finally { setTimeout(() => revoke(url), 1000) }
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '下载失败')
    } finally {
      setBusy(false)
    }
  }
  return <div className="flex items-center gap-2 px-3 py-1 text-xs">
    <button type="button" disabled={busy} className={buttonClass} onClick={() => void save()}>
      {busy ? '下载中…' : label}
    </button>
    {error && <span role="alert">{error}</span>}
  </div>
}
