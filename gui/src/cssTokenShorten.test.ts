import { mkdirSync, mkdtempSync, readFileSync, readdirSync, realpathSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { build } from 'vite'
import { expect, it } from 'vitest'
import { cssTokenShortenPlugin } from './cssTokenShorten'

it('hashes final CSS and propagates mapping changes into lazy imports', async () => {
  const root = realpathSync(mkdtempSync(join(tmpdir(), 'morrow-css-')))
  const src = join(root, 'src')
  const dist = join(root, 'dist')
  const write = (file: string, data: string) => writeFileSync(join(src, file), data)
  async function compile(extra: string) {
    write('main.css', ':root{--shared-color:red;--runtime-color:blue;' + extra + '}')
    await build({
      root, configFile: false, logLevel: 'silent', base: './',
      plugins: [cssTokenShortenPlugin()],
      build: { cssMinify: 'lightningcss' },
    })
    const html = readFileSync(join(dist, 'index.html'), 'utf8')
    const assets = new Map(readdirSync(join(dist, 'assets')).map(name =>
      [name, readFileSync(join(dist, 'assets', name), 'utf8')] as const))
    const entry = [...assets.keys()].find(name => name.endsWith('.js') && html.includes(name))!
    const main = [...assets.keys()].find(name => name.endsWith('.css') && html.includes(name))!
    const lazy = [...assets.keys()].find(name => name.startsWith('lazy-') && name.endsWith('.css'))!
    expect(assets.get(entry)).toContain(lazy)
    expect(assets.get(main)).toContain('--runtime-color:')
    const token = assets.get(lazy)?.match(/var\((--m[0-9a-z]+)\)/)?.[1]
    expect(token).toBeDefined()
    expect(assets.get(main)).toContain(token + ':')
    return { assets, lazy, entry }
  }
  try {
    mkdirSync(src)
    writeFileSync(join(root, 'index.html'), '<script type="module" src="./src/main.js"></script>')
    write('main.js', "import './main.css';console.log('--runtime-color');window.openLazy=()=>import('./lazy.js')")
    write('lazy.js', "import './lazy.css';export const label='lazy'")
    write('lazy.css', '.tab{color:var(--shared-color);background:var(--runtime-color)}')
    const before = await compile('')
    // Only the entry changes, displacing the token consumed by unchanged lazy.css.
    const after = await compile('--longer-priority-color:green;--other:var(--longer-priority-color)')
    expect(after.lazy).not.toBe(before.lazy)
    expect(after.entry).not.toBe(before.entry)
    for (const [url, bytes] of before.assets) {
      if (after.assets.has(url)) expect(after.assets.get(url)).toBe(bytes)
    }
    // An external module is absent from the source scan but present in the bundle.
    writeFileSync(join(root, 'external.js'), "console.log('--shared-color')")
    write('main.js', "import '../external.js';import './main.css';import('./lazy.js')")
    await expect(compile('')).rejects.toThrow('Runtime CSS token conflict: --shared-color')
  } finally {
    rmSync(root, { recursive: true, force: true })
  }
})
