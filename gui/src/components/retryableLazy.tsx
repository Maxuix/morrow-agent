import { createElement, lazy, useState, type ComponentProps, type ComponentType } from 'react'
import { AppErrorBoundary, ModuleLoadError } from './ErrorBoundary'

/** Recreate rejected lazy instances on explicit retry; keep the owning page mounted. */
export function retryableLazy<T extends ComponentType<any>>(load: () => Promise<{ default: T }>): ComponentType<ComponentProps<T>> {
  const create = () => lazy(async () => {
    try {
      return await load()
    } catch (error) {
      throw new ModuleLoadError(error)
    }
  })
  let cached = create()
  return function RetryableModule(props: ComponentProps<T>) {
    const [current, setCurrent] = useState(() => cached)
    return <AppErrorBoundary onRetryLoad={() => {
      cached = create()
      setCurrent(() => cached)
    }}>
      {createElement(current as ComponentType<ComponentProps<T>>, props)}
    </AppErrorBoundary>
  }
}
