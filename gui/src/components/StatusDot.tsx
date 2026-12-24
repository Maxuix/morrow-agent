import type { NodeDisplayStatus } from '../views/lib/graph'
import { displayStatusLabel, statusDotClass } from '../views/lib/labels'

/**
 * Status is always dot + text label — color is never the only signal
 * (roadmap §16.5, design decision "运行状态色低饱和化"). `planned` is the
 * plan-review display marker ("尚未执行"), never a backend run status.
 */
export function StatusDot({
  status,
  label,
  className = '',
}: {
  status: NodeDisplayStatus
  label?: string
  className?: string
}) {
  return (
    <span className={`inline-flex items-center gap-2 ${className}`}>
      <span
        aria-hidden="true"
        className={`inline-block size-2.5 shrink-0 rounded-full ${statusDotClass(status)}`}
      />
      <span>{label ?? displayStatusLabel(status)}</span>
    </span>
  )
}
