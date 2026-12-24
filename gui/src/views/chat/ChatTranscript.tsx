import { Fragment, type ReactNode, type RefObject } from 'react'
import type { buildTranscript, TranscriptEntry } from '../lib/transcript'

type HistoryPage = {cursor: string | null; loading: boolean; onOlder: () => unknown}

export function ChatTranscript({scroll, onScroll, transcript, renderEntry, history, operations, runs, hidden = false}: {
  scroll: RefObject<HTMLDivElement | null>
  onScroll: () => void
  transcript: ReturnType<typeof buildTranscript>
  renderEntry: (entry: TranscriptEntry) => ReactNode
  history: HistoryPage & {trimmed: boolean; onLatest: () => void}
  operations: HistoryPage
  runs: HistoryPage & {browsing: boolean; error: string | null; onLatest: () => unknown}
  hidden?: boolean
}) {
  return <div className="chat-transcript" ref={scroll} aria-label="对话历史" onScroll={onScroll} hidden={hidden} inert={hidden}>
    <div className="chat-reading">
      {operations.cursor && <button className="editor-button" disabled={operations.loading}
        onClick={() => void operations.onOlder()}>更早的工作流操作</button>}
      {history.cursor && <button className="editor-button" disabled={history.loading}
        onClick={() => void history.onOlder()}>{history.loading ? '加载中…' : '加载更早消息'}</button>}
      {history.trimmed && <p className="text-xs text-secondary">
        <button className="editor-button" onClick={history.onLatest}>返回最新历史</button>
      </p>}
      {transcript.empty && <div className="chat-empty"><h3>今天想完成什么？</h3></div>}
      {transcript.entries.map(entry => <Fragment key={entry.id}>{renderEntry(entry)}</Fragment>)}
      {runs.cursor && <button className="editor-button" disabled={runs.loading}
        onClick={() => void runs.onOlder()}>更早的工作流任务</button>}
      {runs.browsing && <button className="editor-button" onClick={() => void runs.onLatest()}>返回最新工作流任务</button>}
      {runs.error && <p role="alert" className="text-sm text-failed">{runs.error}</p>}
    </div>
  </div>
}
