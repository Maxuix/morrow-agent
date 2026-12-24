import { readdirSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import type { Plugin } from 'vite'

const CSS_VAR_DEF = /(?<![A-Za-z0-9_-])(--[a-z][a-z0-9-]+)\s*:/g
const CSS_VAR_REF = /(?<![A-Za-z0-9_-])(--[a-z][a-z0-9-]+)(?![A-Za-z0-9_-])/g

function shouldSkipToken(name: string): boolean {
  return (
    name.startsWith('--tw-') ||
    name.startsWith('--xy-') ||
    name.startsWith('--cm-') ||
    name.startsWith('--lightningcss-') ||
    name.startsWith('--m') && /^--m[0-9a-z]+$/.test(name) && name.length <= 5
  )
}

// Build one mapping before processing any module. A token can be defined in the
// entry stylesheet but consumed only by a dynamically imported component.
function tokenMap(root: string) {
  const src = join(root, 'src')
  let nonCssText = readFileSync(join(root, 'index.html'), 'utf8')
  let combinedCss = ''
  for (const file of readdirSync(src, { recursive: true, encoding: 'utf8' }).sort()) {
    if (file.endsWith('.css')) {
      combinedCss += '\n' + readFileSync(join(src, file), 'utf8')
    } else if (/\.(?:[cm]?[jt]sx?|html)$/.test(file) && !file.includes('.test.')) {
      nonCssText += '\n' + readFileSync(join(src, file), 'utf8')
    }
  }

  const counts = new Map<string, number>()
  const defined = new Set<string>()
  const allExisting = new Set<string>()

  for (const match of combinedCss.matchAll(CSS_VAR_DEF)) {
    defined.add(match[1])
  }
  for (const match of combinedCss.matchAll(CSS_VAR_REF)) {
    const name = match[1]
    allExisting.add(name)
    counts.set(name, (counts.get(name) ?? 0) + 1)
  }

  const candidates = [...defined]
    .filter((name) => {
      if (shouldSkipToken(name)) return false
      if (nonCssText.includes(name)) return false
      const count = counts.get(name) ?? 0
      return count >= 2 && count * (name.length - 4) > 8
    })
    .sort((a, b) => (counts.get(b) ?? 0) * b.length - (counts.get(a) ?? 0) * a.length)

  const mapping = new Map<string, string>()
  let index = 0
  for (const name of candidates) {
    let short = ''
    do {
      short = `--m${index.toString(36)}`
      index += 1
    } while (allExisting.has(short) || nonCssText.includes(short))
    allExisting.add(short)
    mapping.set(name, short)
  }

  return mapping
}

export function cssTokenShortenPlugin(): Plugin {
  let mapping = new Map<string, string>()
  return {
    name: 'morrow:css-token-shorten',
    apply: 'build',
    configResolved(config) {
      mapping = tokenMap(config.root)
    },
    // A dependency or code generator may introduce a runtime reference that
    // wasn't visible in src. Reject that build instead of shipping a broken theme.
    generateBundle(_options, bundle) {
      const reserved = new Set([...mapping.keys(), ...mapping.values()])
      for (const item of Object.values(bundle)) {
        if (item.type !== 'chunk' && !item.fileName.endsWith('.html')) continue
        const source = item.type === 'chunk' ? item.code : item.source
        const text = typeof source === 'string' ? source : Buffer.from(source).toString('utf8')
        for (const [name] of text.matchAll(CSS_VAR_REF)) {
          if (reserved.has(name)) this.error(`Runtime CSS token conflict: ${name}`)
        }
      }
    },
    // Normal plugins run after CSS imports are resolved and before Vite extracts
    // and hashes CSS. Never mutate a named immutable asset in generateBundle.
    transform(css, id) {
      if (!id.endsWith('.css') || mapping.size === 0) return
      return css.replace(CSS_VAR_REF, name => mapping.get(name) ?? name)
    },
  }
}
