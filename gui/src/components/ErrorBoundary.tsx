import { Component, type ErrorInfo, type ReactNode } from 'react'

interface BoundaryState { error: Error | null }

export class ModuleLoadError extends Error {
  readonly requiresReload: boolean
  constructor(cause: unknown) {
    super(cause instanceof Error ? cause.message : String(cause), { cause })
    this.name = 'ModuleLoadError'
    // Vite caches failed CSS preloads. Recreating React.lazy alone can then
    // render an unstyled module; only an explicit page reload resets that cache.
    this.requiresReload = this.message.startsWith('Unable to preload CSS for ')
  }
}

/**
 * Top-level crash guard for render errors. Without it an uncaught render
 * error unmounts the whole tree and leaves only the dark page background —
 * the "silent black screen". The fallback names the cause and keeps a way
 * back; server-side data is untouched by a client render crash.
 */
export class AppErrorBoundary extends Component<{ children: ReactNode; onRetryLoad?: () => void }, BoundaryState> {
  override state: BoundaryState = { error: null }

  static getDerivedStateFromError(error: unknown): BoundaryState {
    return { error: error instanceof Error ? error : new Error(String(error)) }
  }

  override componentDidCatch(error: Error, info: ErrorInfo) {
    console.error(error, info.componentStack)
  }

  override render() {
    const error = this.state.error
    if (error === null) return this.props.children
    const moduleFailure = error instanceof ModuleLoadError
    const reloadRequired = moduleFailure && error.requiresReload
    return <div className="p-6" role="alert">
      <h2 className="text-lg font-medium">{moduleFailure ? '界面加载失败' : '界面渲染出错'}</h2>
      <p className="mt-2 text-sm text-secondary">{reloadRequired ? '样式资源加载失败，请重新加载页面以完整恢复界面。' : '请重试此区域。'}重新加载页面可能丢失未保存的输入。</p>
      <pre className="mt-3 max-h-60 overflow-auto whitespace-pre-wrap break-words rounded border border-subtle p-2 text-xs">{error.message}</pre>
      <div className="mt-4 flex gap-2">
        {(!moduleFailure || (this.props.onRetryLoad && !reloadRequired)) && <button className="editor-button" onClick={() => {
          if (moduleFailure) this.props.onRetryLoad?.()
          this.setState({ error: null })
        }}>{moduleFailure ? '重试加载' : '重试渲染'}</button>}
        <button className="editor-button" onClick={() => window.location.reload()}>重新加载页面</button>
      </div>
    </div>
  }
}
