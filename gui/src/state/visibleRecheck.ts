/** Reconcile durable state after missed events and when a tab becomes visible. */
export const VISIBLE_RECHECK_MS = 90_000

export class VisibleRecheck {
  private timer: ReturnType<typeof setTimeout> | null = null
  private running = false

  constructor(private readonly check: () => void) {}

  start() {
    if (!this.running) globalThis.document?.addEventListener('visibilitychange', this.onVisibility)
    this.running = true
    this.schedule()
  }

  stop() {
    this.running = false
    this.clear()
    globalThis.document?.removeEventListener('visibilitychange', this.onVisibility)
  }

  private clear() {
    if (this.timer !== null) clearTimeout(this.timer)
    this.timer = null
  }

  private schedule() {
    this.clear()
    if (this.running && !globalThis.document?.hidden) {
      this.timer = setTimeout(this.onVisibility, VISIBLE_RECHECK_MS)
    }
  }

  private onVisibility = () => {
    if (this.running && !globalThis.document?.hidden) this.check()
    this.schedule()
  }
}
