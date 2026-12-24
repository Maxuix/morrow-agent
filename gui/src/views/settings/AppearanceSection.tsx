import { useRef, type KeyboardEvent } from 'react'
import { THEME_LABELS, THEME_VALUES, type Theme } from '../../state/theme'

/**
 * Light / dark / follow-system picker. The parent owns persistence and the
 * documentElement preview so the rest of the shell stays in sync.
 */
export function AppearanceSection({
  theme,
  onThemeChange,
}: {
  theme: Theme
  onThemeChange: (theme: Theme) => void
}) {
  const buttonRefs = useRef<Partial<Record<Theme, HTMLButtonElement | null>>>({})

  const handleKeyDown = (index: number, event: KeyboardEvent<HTMLButtonElement>) => {
    let nextIndex: number | null = null
    if (event.key === 'ArrowRight' || event.key === 'ArrowDown') {
      nextIndex = (index + 1) % THEME_VALUES.length
    } else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') {
      nextIndex = (index - 1 + THEME_VALUES.length) % THEME_VALUES.length
    } else if (event.key === 'Home') {
      nextIndex = 0
    } else if (event.key === 'End') {
      nextIndex = THEME_VALUES.length - 1
    }
    if (nextIndex === null) return
    event.preventDefault()
    const nextTheme = THEME_VALUES[nextIndex]!
    onThemeChange(nextTheme)
    buttonRefs.current[nextTheme]?.focus()
  }

  return (
    <section className="settings-page" aria-label="外观">
      <div className="settings-content">
        <header className="settings-heading">
          <h2>外观主题</h2>
          <p className="settings-summary-meta" role="status">
            当前已选：{THEME_LABELS[theme]}
          </p>
        </header>
        <div className="theme-choices appearance-theme-choices" role="group" aria-label="外观主题">
          {THEME_VALUES.map((value, index) => {
            const active = theme === value
            return (
              <button
                key={value}
                ref={node => { buttonRefs.current[value] = node }}
                type="button"
                aria-label={THEME_LABELS[value]}
                aria-pressed={active}
                className={active ? 'is-active' : undefined}
                onClick={() => onThemeChange(value)}
                onKeyDown={event => handleKeyDown(index, event)}
              >
                <span aria-hidden="true">{active ? '✓ ' : ''}</span>
                <span>{THEME_LABELS[value]}</span>
              </button>
            )
          })}
        </div>
      </div>
    </section>
  )
}
