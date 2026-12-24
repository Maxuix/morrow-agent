#!/usr/bin/env node
/*
 * Bundle budget check for the GUI build output. Plain node, no deps.
 * Fails (exit 1) if:
 *   - total JS across dist exceeds 2000 KiB
 *   - any single JS file exceeds 500 KiB
 *   - total CSS across dist exceeds 120 KiB
 *   - any font asset is not .woff2
 */
import { readdirSync, statSync } from 'node:fs'
import { join, relative } from 'node:path'
import { fileURLToPath } from 'node:url'

const DIST =
  process.env.MORROW_GUI_DIST ??
  fileURLToPath(new URL('../../src/morrow/gui_static', import.meta.url))

// All emitted JS counts, including lazy and vendor chunks. The current aggregate
// budget includes react-markdown/GFM, the CodeMirror core and language bundles,
// and final Stage 2 M04/M05 workspace/session/directory modules (1900 -> 1960 -> 1980 KiB),
// relaxed to 2000 KiB per owner authorization for F-JOINT-02 so verified Node 24/26
// builds clear the 8 KiB headroom warning (24864 bytes headroom).
// The per-file limit is independent of the aggregate limit.
const JS_BUDGET = 2000 * 1024
const JS_CHUNK_BUDGET = 500 * 1024
const CSS_BUDGET = 120 * 1024
const FONT_EXTENSIONS = new Set(['.woff2', '.woff', '.ttf', '.otf', '.eot'])

function* walk(dir) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const path = join(dir, entry.name)
    if (entry.isDirectory()) yield* walk(path)
    else if (entry.isFile()) yield path
  }
}

const rows = []
let jsBytes = 0
let cssBytes = 0
let fontBytes = 0
let otherBytes = 0
const badFonts = []

for (const path of walk(DIST)) {
  const size = statSync(path).size
  const ext = path.slice(path.lastIndexOf('.')).toLowerCase()
  const rel = relative(DIST, path)
  if (ext === '.js') jsBytes += size
  else if (ext === '.css') cssBytes += size
  else if (FONT_EXTENSIONS.has(ext)) {
    fontBytes += size
    if (ext !== '.woff2') badFonts.push(rel)
  } else otherBytes += size
  rows.push({ rel, size })
}

rows.sort((a, b) => b.size - a.size)

const fmt = (bytes) => `${(bytes / 1024).toFixed(1)} KiB`
const totalBytes = jsBytes + cssBytes + fontBytes + otherBytes

console.log('\nBundle budget report')
console.log('====================')
for (const { rel, size } of rows.slice(0, 12)) {
  console.log(`  ${fmt(size).padStart(10)}  ${rel}`)
}
if (rows.length > 12) console.log(`  ... and ${rows.length - 12} more files`)
console.log('--------------------')
console.log(
  `  JS total:    ${fmt(jsBytes).padStart(10)}  (budget ${fmt(JS_BUDGET)})`,
)
const jsHeadroom = JS_BUDGET - jsBytes
console.log(`  JS headroom: ${jsHeadroom} bytes`)
if (jsHeadroom >= 0 && jsHeadroom < 8 * 1024) {
  console.warn('  JS headroom is below 8 KiB; review bundle growth before adding modules.')
}
const maxJs = rows.find(({ rel }) => rel.endsWith('.js'))
console.log(
  `  JS chunk:    ${fmt(maxJs?.size ?? 0).padStart(10)}  (max ${maxJs?.rel ?? 'none'}, limit ${fmt(JS_CHUNK_BUDGET)})`,
)
console.log(
  `  CSS total:   ${fmt(cssBytes).padStart(10)}  (budget ${fmt(CSS_BUDGET)})`,
)
console.log(`  CSS headroom: ${CSS_BUDGET - cssBytes} bytes`)
if (CSS_BUDGET - cssBytes >= 0 && CSS_BUDGET - cssBytes < 4 * 1024) {
  console.warn('  CSS headroom is below 4 KiB; review stylesheet growth before adding utilities.')
}
console.log(`  Fonts total: ${fmt(fontBytes).padStart(10)}  (woff2 only)`)
console.log(`  Other:       ${fmt(otherBytes).padStart(10)}`)
console.log(`  All files:   ${fmt(totalBytes).padStart(10)}  (${rows.length} files)`)

const failures = []
if (jsBytes > JS_BUDGET) {
  failures.push(`JS total ${fmt(jsBytes)} exceeds budget ${fmt(JS_BUDGET)}`)
}
const oversized = rows.filter(({ rel, size }) => rel.endsWith('.js') && size > JS_CHUNK_BUDGET)
for (const { rel, size } of oversized) {
  failures.push(`JS chunk ${rel} is ${fmt(size)} (limit ${fmt(JS_CHUNK_BUDGET)})`)
}
if (cssBytes > CSS_BUDGET) {
  failures.push(`CSS total ${fmt(cssBytes)} exceeds budget ${fmt(CSS_BUDGET)}`)
}
if (badFonts.length > 0) {
  failures.push(`non-woff2 font assets: ${badFonts.join(', ')}`)
}

if (failures.length > 0) {
  console.error('\nBudget check FAILED:')
  for (const failure of failures) console.error(`  - ${failure}`)
  process.exit(1)
}

console.log('\nBudget check passed.')
