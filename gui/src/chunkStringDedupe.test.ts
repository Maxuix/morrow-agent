import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'
import { build } from 'vite'
import { describe, expect, it } from 'vitest'
import { chunkStringDedupePlugin, dedupeChunkStrings } from './chunkStringDedupe'

interface BuiltOutputChunk {
  type: 'chunk'
  fileName: string
  name: string
  code: string
  moduleIds: string[]
}

function getOutputChunks(result: Awaited<ReturnType<typeof build>>): BuiltOutputChunk[] {
  const outputs = Array.isArray(result) ? result : [result]
  const chunks: BuiltOutputChunk[] = []
  for (const output of outputs) {
    if ('output' in output) {
      for (const item of output.output) {
        if (item.type === 'chunk') {
          chunks.push(item as unknown as BuiltOutputChunk)
        }
      }
    }
  }
  return chunks
}

async function runViteBuild(
  files: Record<string, string>,
  options: {
    entry?: string
    usePlugin: boolean
    minify?: false | 'terser'
    sourcemap?: boolean
    format?: 'es' | 'cjs'
    assetsInlineLimit?: number
    manualChunks?: (id: string) => string | undefined
  },
): Promise<{ root: string; chunks: BuiltOutputChunk[] }> {
  const root = mkdtempSync(join(tmpdir(), 'morrow-chunk-dedupe-'))
  for (const [relPath, content] of Object.entries(files)) {
    const absPath = join(root, relPath)
    mkdirSync(join(absPath, '..'), { recursive: true })
    writeFileSync(absPath, content, 'utf8')
  }
  const entry = join(root, options.entry ?? 'gui/src/entry.js')
  const result = await build({
    root,
    configFile: false,
    logLevel: 'silent',
    plugins: options.usePlugin ? [chunkStringDedupePlugin()] : [],
    build: {
      write: false,
      minify: options.minify ?? false,
      sourcemap: options.sourcemap ?? false,
      ...(options.assetsInlineLimit !== undefined
        ? { assetsInlineLimit: options.assetsInlineLimit }
        : {}),
      terserOptions: {
        ecma: 2020,
        compress: { passes: 3 },
      },
      rollupOptions: {
        input: entry,
        preserveEntrySignatures: 'exports-only',
        output: {
          format: options.format ?? 'es',
          entryFileNames: '[name].js',
          chunkFileNames: '[name].js',
          ...(options.manualChunks ? { manualChunks: options.manualChunks } : {}),
        },
      },
    },
  })
  return { root, chunks: getOutputChunks(result) }
}

function createRenderChunkParserCapture(): {
  plugin: ReturnType<typeof chunkStringDedupePlugin>
  parseWithRollup: (code: string) => Promise<string | null>
} {
  let capturedCode: string | null = null
  const dedupePlugin = chunkStringDedupePlugin()
  return {
    plugin: dedupePlugin,
    async parseWithRollup(sampleCode: string): Promise<string | null> {
      const root = mkdtempSync(join(tmpdir(), 'morrow-parse-capture-'))
      try {
        const guiDir = join(root, 'gui', 'src')
        mkdirSync(guiDir, { recursive: true })
        writeFileSync(join(guiDir, 'entry.js'), 'export const x = 1\n', 'utf8')
        await build({
          root,
          configFile: false,
          logLevel: 'silent',
          plugins: [
            {
              name: 'test:capture-parse',
              renderChunk(_code, chunk, outputOptions) {
                const hook = dedupePlugin.renderChunk
                if (typeof hook !== 'function') return null
                const fakeChunk = {
                  ...chunk,
                  name: 'app',
                  moduleIds: [join(guiDir, 'entry.js')],
                }
                const res = hook.call(this, sampleCode, fakeChunk, outputOptions, {
                  chunks: {},
                })
                if (res && typeof res === 'object' && 'code' in res) {
                  capturedCode = res.code
                } else {
                  capturedCode = null
                }
                return null
              },
            },
          ],
          build: {
            write: false,
            minify: false,
            sourcemap: false,
            rollupOptions: { input: join(guiDir, 'entry.js') },
          },
        })
        return capturedCode
      } finally {
        rmSync(root, { recursive: true, force: true })
      }
    },
  }
}

describe('chunkStringDedupePlugin', () => {
  it('is build-only and skips non-ESM, sourcemap, vendor, and non-app chunks', async () => {
    const plugin = chunkStringDedupePlugin()
    expect(plugin.apply).toBe('build')

    const repeated = 'shared-app-literal-value'
    const source = `export const a = { k: ${JSON.stringify(repeated)}, m: ${JSON.stringify(repeated)} }\n`

    // Non-app / vendor chunk via real Vite build
    const builtVendor = await runViteBuild(
      {
        'node_modules/fake-vendor/index.js': source,
        'gui/src/entry.js': `export { a } from '../../node_modules/fake-vendor/index.js'\n`,
      },
      {
        usePlugin: true,
        manualChunks(id) {
          return id.includes('node_modules') ? 'vendor-fake' : undefined
        },
      },
    )
    try {
      const vendorChunk = builtVendor.chunks.find((c) => c.name === 'vendor-fake')
      expect(vendorChunk).toBeDefined()
      expect(vendorChunk!.code).not.toContain('const _s')
    } finally {
      rmSync(builtVendor.root, { recursive: true, force: true })
    }

    // Non-app entry path (does not contain gui/src/)
    const builtOutside = await runViteBuild(
      {
        'other/entry.js': source,
      },
      {
        entry: 'other/entry.js',
        usePlugin: true,
      },
    )
    try {
      expect(builtOutside.chunks[0].code).not.toContain('const _s')
    } finally {
      rmSync(builtOutside.root, { recursive: true, force: true })
    }

    // Sourcemap enabled -> skipped
    const builtMap = await runViteBuild(
      {
        'gui/src/entry.js': source,
      },
      {
        usePlugin: true,
        sourcemap: true,
      },
    )
    try {
      expect(builtMap.chunks[0].code).not.toContain('const _s')
    } finally {
      rmSync(builtMap.root, { recursive: true, force: true })
    }

    // CJS format -> skipped
    const builtCjs = await runViteBuild(
      {
        'gui/src/entry.js': source,
      },
      {
        usePlugin: true,
        format: 'cjs',
      },
    )
    try {
      expect(builtCjs.chunks[0].code).not.toContain('const _s')
    } finally {
      rmSync(builtCjs.root, { recursive: true, force: true })
    }
  }, 20000)

  it('preserves semantics across property keys, destructuring, Unicode, escapes, directives, nested shadowing, dynamic imports, placeholders, ASI, and singletons', async () => {
    const { parseWithRollup } = createRenderChunkParserCapture()

    const repeatedProp = 'flex items-center gap-2'
    const repeatedUnicode = '你好世界🚀\n\t"\\\u0020\u2028\u2029'
    const repeatedCmp = 'status-running-state'
    const repeatedCall = 'telemetry-event-name'
    const singleLong = 'only-appears-once-in-entire-chunk-should-stay-inline'
    const short8x2 = '12345678'
    const threshold9x2 = '123456789'

    const rawChunk = [
      '"use strict";',
      '"use custom-directive";',
      'import { ext } from "./dep.js";',
      `const { preservedDefault = ${JSON.stringify(repeatedProp)} } = { preservedDefault: undefined };`,
      `const shorthand = ${JSON.stringify(repeatedProp)};`,
      `export const obj = {`,
      `  ${JSON.stringify(repeatedProp)}: ${JSON.stringify(repeatedProp)},`,
      `  [${JSON.stringify(repeatedCall)}]: ${JSON.stringify(repeatedCall)},`,
      `  shorthand,`,
      `  preservedDefault,`,
      `  unicode1: ${JSON.stringify(repeatedUnicode)},`,
      `  unicode2: "你好世界🚀\\n\\t\\"\\\\\\u0020\\u2028\\u2029",`,
      `  single: ${JSON.stringify(singleLong)},`,
      `  belowThresholdA: ${JSON.stringify(short8x2)},`,
      `  belowThresholdB: ${JSON.stringify(short8x2)},`,
      `  atThresholdA: ${JSON.stringify(threshold9x2)},`,
      `  atThresholdB: ${JSON.stringify(threshold9x2)},`,
      `  preload: "__VITE_PRELOAD__",`,
      `  preload2: "__VITE_PRELOAD__",`,
      `  asset: "__VITE_ASSET__123456__",`,
      `  asset2: "__VITE_ASSET__123456__",`,
      `};`,
      `function check(x) { return${JSON.stringify(repeatedCmp)}===x || x!==${JSON.stringify(repeatedCmp)}; }`,
      `function shadowed(_s0) {`,
      `  const _s1 = "inner-shadow-1";`,
      `  const _s2 = "inner-shadow-2";`,
      `  return {`,
      `    inner0: _s0,`,
      `    inner1: _s1,`,
      `    inner2: _s2,`,
      `    val: ${JSON.stringify(repeatedProp)},`,
      `    called: [capture(${JSON.stringify(repeatedCall)}), capture(${JSON.stringify(repeatedCall)})],`,
      `  };`,
      `}`,
      `function capture(v) { return v; }`,
      `export async function loadLazy(flag) {`,
      `  if (flag) return import("./lazy-target.js");`,
      `  return import("./lazy-target.js", { with: { type: "json" } });`,
      `}`,
      'function pick(flag) { return flag ? "choice-first" : "choice-second"; }',
      'function alternate(flag) { return flag ? "choice-second" : "choice-first"; }',
      `export function runAll() {`,
      '  obj.choices = [alternate(false), pick(true), pick(false), alternate(true)];',
      `  return {`,
      `    ext,`,
      `    obj,`,
      `    cmpTrue: check(${JSON.stringify(repeatedCmp)}),`,
      `    cmpFalse: check("other"),`,
      `    shadowed: shadowed("arg-shadow-0"),`,
      `  };`,
      `}`,
      '',
    ].join('\n')

    const transformed = await parseWithRollup(rawChunk)
    expect(transformed).not.toBeNull()
    const code = transformed!

    // Directives stay at the very top before generated const declarations
    expect(code.startsWith('"use strict";\n"use custom-directive";\nimport { ext } from "./dep.js";\nconst ')).toBe(true)

    // Property keys (literal and computed), singletons, below-threshold, placeholders, dynamic imports stay untouched
    expect(code).toContain(`${JSON.stringify(repeatedProp)}:`)
    expect(code).toContain(`[${JSON.stringify(repeatedCall)}]:`)
    expect(code).toContain(`single: ${JSON.stringify(singleLong)}`)
    expect(code).toContain(`belowThresholdA: ${JSON.stringify(short8x2)}`)
    expect(code).toContain(`belowThresholdB: ${JSON.stringify(short8x2)}`)
    expect(code).toContain(`atThresholdA: _s`)
    expect(code.match(/choice-first/g)).toHaveLength(1)
    expect(code.match(/choice-second/g)).toHaveLength(1)
    expect(code).toContain(`preload: "__VITE_PRELOAD__"`)
    expect(code).toContain(`asset: "__VITE_ASSET__123456__"`)
    expect(code).toContain('import("./lazy-target.js")')
    expect(code).toContain('import("./lazy-target.js", { with: { type: "json" } })')

    // Nested-scope shadowed names _s0, _s1, _s2 must NOT be reused by top-level bindings
    const declLine = code.split('\n').find((line) => line.startsWith('const _s'))!
    expect(declLine).toBeDefined()
    expect(declLine).not.toMatch(/\b_s0=/)
    expect(declLine).not.toMatch(/\b_s1=/)
    expect(declLine).not.toMatch(/\b_s2=/)

    // Keyword-adjacent return"..."===x gets separating space rather than merging into return_s3===x
    expect(code).not.toMatch(/return_s\d+/)
    expect(code).toMatch(/return _s\d+===x/)

    // Verify Unicode equivalence collapsed both literals into a single binding
    expect(code.match(/你好世界🚀/g)?.length).toBe(1)

    // Actually execute the transformed ESM chunk in Node via temp files to prove exact runtime semantics
    const execDir = mkdtempSync(join(tmpdir(), 'morrow-exec-'))
    try {
      writeFileSync(join(execDir, 'dep.js'), 'export const ext = "dep-ok";\n', 'utf8')
      writeFileSync(join(execDir, 'lazy-target.js'), 'export default { ok: true };\n', 'utf8')
      writeFileSync(join(execDir, 'chunk.mjs'), code, 'utf8')
      const mod = (await import(pathToFileURL(join(execDir, 'chunk.mjs')).href)) as {
        runAll: () => {
          ext: string
          obj: Record<string, unknown>
          cmpTrue: boolean
          cmpFalse: boolean
          shadowed: {
            inner0: string
            inner1: string
            inner2: string
            val: string
            called: string[]
          }
        }
        loadLazy: (flag: boolean) => Promise<{ default: { ok: boolean } }>
      }
      const res = mod.runAll()
      expect(res.ext).toBe('dep-ok')
      expect(res.obj[repeatedProp]).toBe(repeatedProp)
      expect(res.obj[repeatedCall]).toBe(repeatedCall)
      expect(res.obj.shorthand).toBe(repeatedProp)
      expect(res.obj.preservedDefault).toBe(repeatedProp)
      expect(res.obj.unicode1).toBe(repeatedUnicode)
      expect(res.obj.unicode2).toBe(repeatedUnicode)
      expect(res.obj.single).toBe(singleLong)
      expect(res.obj.choices).toEqual(['choice-first', 'choice-first', 'choice-second', 'choice-second'])
      expect(res.obj.belowThresholdA).toBe(short8x2)
      expect(res.obj.atThresholdA).toBe(threshold9x2)
      expect(res.obj.atThresholdB).toBe(threshold9x2)
      expect(res.cmpTrue).toBe(true)
      expect(res.cmpFalse).toBe(true)
      expect(res.shadowed).toEqual({
        inner0: 'arg-shadow-0',
        inner1: 'inner-shadow-1',
        inner2: 'inner-shadow-2',
        val: repeatedProp,
        called: [repeatedCall, repeatedCall],
      })
      expect((await mod.loadLazy(true)).default.ok).toBe(true)
    } finally {
      rmSync(execDir, { recursive: true, force: true })
    }
  }, 20000)

  it('proves real byte savings in an ESM app chunk after Vite + Terser minification', async () => {
    const repeatedClass = 'flex items-center justify-between gap-2 rounded-md border px-3 py-2 text-sm'
    const repeatedAction = 'assistant.workflow.execution.status.updated'
    const repeatedState = 'awaiting-user-approval-confirmation'

    const viewLines = Array.from({ length: 12 }, (_, idx) => {
      return [
        `export function renderItem${idx}(state, emit) {`,
        `  if (state === ${JSON.stringify(repeatedState)}) {`,
        `    emit(${JSON.stringify(repeatedAction)}, { slot: ${idx}, className: ${JSON.stringify(repeatedClass)} });`,
        `  }`,
        `  return {`,
        `    id: ${idx},`,
        `    active: state !== ${JSON.stringify(repeatedState)},`,
        `    className: ${JSON.stringify(repeatedClass)},`,
        `    action: ${JSON.stringify(repeatedAction)},`,
        `  };`,
        `}`,
      ].join('\n')
    }).join('\n')

    const files = {
      'gui/src/views.js': viewLines,
      'gui/src/entry.js': [
        `import * as views from './views.js';`,
        `export function run(state) {`,
        `  const calls = [];`,
        `  const items = [];`,
        `  for (let i = 0; i < 12; i++) {`,
        `    items.push(views['renderItem' + i](state, (a, b) => calls.push([a, b])));`,
        `  }`,
        `  return { calls, items };`,
        `}`,
      ].join('\n'),
    }

    const baseline = await runViteBuild(files, { usePlugin: false, minify: 'terser' })
    const optimized = await runViteBuild(files, { usePlugin: true, minify: 'terser' })

    try {
      const baseCode = baseline.chunks[0].code
      const optCode = optimized.chunks[0].code

      expect(Buffer.byteLength(optCode, 'utf8')).toBeLessThan(Buffer.byteLength(baseCode, 'utf8'))
      // Terser should have mangled the injected _s* bindings in ESM module scope
      expect(optCode).not.toMatch(/\b_s0\b/)
      // Repeated long literal should appear only once in the minified chunk
      expect(optCode.match(new RegExp(repeatedClass, 'g'))?.length).toBe(1)
      expect(optCode.match(new RegExp(repeatedAction, 'g'))?.length).toBe(1)
      expect(optCode.match(new RegExp(repeatedState, 'g'))?.length).toBe(1)

      // Runtime parity between baseline and optimized minified ESM chunks
      const execDir = mkdtempSync(join(tmpdir(), 'morrow-parity-'))
      try {
        writeFileSync(join(execDir, 'base.mjs'), baseCode, 'utf8')
        writeFileSync(join(execDir, 'opt.mjs'), optCode, 'utf8')
        const baseMod = (await import(pathToFileURL(join(execDir, 'base.mjs')).href)) as {
          run: (state: string) => unknown
        }
        const optMod = (await import(pathToFileURL(join(execDir, 'opt.mjs')).href)) as {
          run: (state: string) => unknown
        }
        expect(optMod.run(repeatedState)).toEqual(baseMod.run(repeatedState))
        expect(optMod.run('other')).toEqual(baseMod.run('other'))
      } finally {
        rmSync(execDir, { recursive: true, force: true })
      }
    } finally {
      rmSync(baseline.root, { recursive: true, force: true })
      rmSync(optimized.root, { recursive: true, force: true })
    }
  }, 20000)

  it('handles direct dedupeChunkStrings null returns, non-target syntax, and ASI without semicolons', async () => {
    const fakeParser = () => ({ type: 'NotProgram', start: 0, end: 0 })
    expect(dedupeChunkStrings('const a = 1', fakeParser)).toBeNull()

    const { parseWithRollup } = createRenderChunkParserCapture()
    const str = 'non-target-repeated-string'
    const noSemiChunk = [
      '"use strict"',
      'import { dep } from "./dep.js"',
      `const { d = ${JSON.stringify(str)} } = {}`,
      `export function checkAsi(arg, x) {`,
      `  const [a] = [${JSON.stringify(str)}]`,
      `  let s = ""`,
      `  switch (arg) { case ${JSON.stringify(str)}: s = "hit"; break }`,
      `  const loose = x == ${JSON.stringify(str)} || x != ${JSON.stringify(str)}`,
      `  const built = new Error(${JSON.stringify(str)})`,
      `  const obj = {`,
      `    dep,`,
      `    get g() { return ${JSON.stringify(str)} },`,
      `    m() { return ${JSON.stringify(str)} },`,
      `    v1: ${JSON.stringify(str)},`,
      `    v2: ${JSON.stringify(str)},`,
      `  }`,
      `  if (x === "asi-return") {`,
      `    return`,
      `    ${JSON.stringify(str)} === x`,
      `  }`,
      `  return { d, a, s, loose, msg: built.message, obj }`,
      `}`,
      '',
    ].join('\n')

    const rewritten = await parseWithRollup(noSemiChunk)
    expect(rewritten).not.toBeNull()
    const code = rewritten!
    // Only v1 and v2 are eligible safe positions, so 2 replacements + 1 declaration = 3 occurrences of _s0,
    // while destructuring default, ArrayExpression, SwitchCase, ==/!=, new Error, getter, method stay inline literals.
    expect(code.startsWith('"use strict"\nimport { dep } from "./dep.js";\nconst _s0=')).toBe(true)
    expect(code).toContain(`const { d = ${JSON.stringify(str)} } = {}`)
    expect(code).toContain(`[${JSON.stringify(str)}]`)
    expect(code).toContain(`case ${JSON.stringify(str)}:`)
    expect(code).toContain(`x == ${JSON.stringify(str)} || x != ${JSON.stringify(str)}`)
    expect(code).toContain(`new Error(${JSON.stringify(str)})`)
    expect(code).toContain(`v1: _s0`)
    expect(code).toContain(`v2: _s0`)
    // ASI newline after bare `return` must remain preserved (returns undefined, not `_s0 === x`)
    expect(code).toContain('return\n')

    const execDir = mkdtempSync(join(tmpdir(), 'morrow-asi-'))
    try {
      writeFileSync(join(execDir, 'dep.js'), 'export const dep = 42;\n', 'utf8')
      writeFileSync(join(execDir, 'chunk.mjs'), code, 'utf8')
      const mod = (await import(pathToFileURL(join(execDir, 'chunk.mjs')).href)) as {
        checkAsi: (arg: string, x: string) => unknown
      }
      expect(mod.checkAsi(str, 'asi-return')).toBeUndefined()
      expect(mod.checkAsi(str, str)).toEqual({
        d: str,
        a: str,
        s: 'hit',
        loose: true,
        msg: str,
        obj: { dep: 42, g: str, m: expect.any(Function), v1: str, v2: str },
      })
    } finally {
      rmSync(execDir, { recursive: true, force: true })
    }
  }, 20000)

  it('preserves Vite dynamic import preloading and resource URLs in real multi-chunk builds', async () => {
    const repeated = 'shared-dynamic-chunk-label'
    const built = await runViteBuild(
      {
        'gui/src/asset.txt': 'hello asset',
        'gui/src/lazy.css': '.box { color: red; }\n',
        'gui/src/lazy.js': [
          `import './lazy.css';`,
          `export const lazyMeta = {`,
          `  a: ${JSON.stringify(repeated)},`,
          `  b: ${JSON.stringify(repeated)},`,
          `};`,
        ].join('\n'),
        'gui/src/entry.js': [
          `export const assetUrl = new URL('./asset.txt', import.meta.url).href;`,
          `export const entryMeta = {`,
          `  a: ${JSON.stringify(repeated)},`,
          `  b: ${JSON.stringify(repeated)},`,
          `};`,
          `export function loadLazy() {`,
          `  return import('./lazy.js');`,
          `}`,
        ].join('\n'),
      },
      { usePlugin: true, minify: 'terser', assetsInlineLimit: 0 },
    )

    try {
      expect(built.chunks.length).toBeGreaterThanOrEqual(2)
      const entryChunk = built.chunks.find((c) => c.name === 'entry')!
      const lazyChunk = built.chunks.find((c) => c.name === 'lazy')!
      expect(entryChunk).toBeDefined()
      expect(lazyChunk).toBeDefined()
      // __VITE_PRELOAD__ must remain resolvable by Vite into the CSS dep array (not replaced/broken)
      expect(entryChunk.code).not.toContain('__VITE_PRELOAD__')
      expect(entryChunk.code).toContain('.css')
      expect(entryChunk.code).toContain('import(')

      const outDir = mkdtempSync(join(tmpdir(), 'morrow-dynamic-'))
      try {
        for (const chunk of built.chunks) {
          writeFileSync(join(outDir, chunk.fileName), chunk.code, 'utf8')
        }
        const entryMod = (await import(pathToFileURL(join(outDir, entryChunk.fileName)).href)) as {
          assetUrl: string
          entryMeta: { a: string; b: string }
          loadLazy: () => Promise<{ lazyMeta: { a: string; b: string } }>
        }
        expect(entryMod.assetUrl).toMatch(/assets\/asset-.*\.txt$/)
        expect(entryMod.entryMeta).toEqual({ a: repeated, b: repeated })
        const appendedLinks: Array<{ rel?: string; href?: string }> = []
        const prevDocument = (globalThis as { document?: unknown }).document
        ;(globalThis as { document?: unknown }).document = {
          getElementsByTagName: () => [],
          querySelector: () => null,
          createElement: () => {
            const el: {
              rel?: string
              href?: string
              addEventListener: (event: string, cb: () => void) => void
            } = {
              addEventListener(event, cb) {
                if (event === 'load') queueMicrotask(cb)
              },
            }
            return el
          },
          head: {
            appendChild(el: { rel?: string; href?: string }) {
              appendedLinks.push(el)
            },
          },
        }
        try {
          const lazyMod = await entryMod.loadLazy()
          expect(lazyMod.lazyMeta).toEqual({ a: repeated, b: repeated })
          expect(appendedLinks.some((l) => l.rel === 'stylesheet' && l.href?.endsWith('.css'))).toBe(
            true,
          )
        } finally {
          if (prevDocument === undefined) {
            delete (globalThis as { document?: unknown }).document
          } else {
            ;(globalThis as { document?: unknown }).document = prevDocument
          }
        }
      } finally {
        rmSync(outDir, { recursive: true, force: true })
      }
    } finally {
      rmSync(built.root, { recursive: true, force: true })
    }
  }, 20000)
})
