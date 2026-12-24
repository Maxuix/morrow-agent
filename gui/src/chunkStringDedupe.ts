import type { Plugin } from 'vite'

interface AstNode {
  type: string
  start: number
  end: number
  [key: string]: unknown
}

interface StringCandidate {
  start: number
  end: number
  value: string
  computedKey?: boolean
}

const MIN_BYTE_SAVINGS = 9

const SKIPPED_CALL_IDENTIFIERS = new Set(['require', 'importScripts', 'eval', 'Function'])

function normalizeModuleId(id: string): string {
  return id.replace(/\\/g, '/')
}

function isProjectAppChunk(chunk: { name: string; moduleIds: string[] }): boolean {
  if (chunk.name === 'vendor' || chunk.name.startsWith('vendor-')) return false
  return chunk.moduleIds.some((id) => {
    if (id.startsWith('\0')) return false
    const normalized = normalizeModuleId(id)
    if (normalized.includes('/node_modules/')) return false
    return normalized.startsWith('gui/src/') || normalized.includes('/gui/src/')
  })
}

function isAstNode(value: unknown): value is AstNode {
  return (
    typeof value === 'object' &&
    value !== null &&
    typeof (value as { type?: unknown }).type === 'string' &&
    typeof (value as { start?: unknown }).start === 'number' &&
    typeof (value as { end?: unknown }).end === 'number'
  )
}

function isSkippedCallTarget(callee: unknown): boolean {
  if (!isAstNode(callee)) return false
  if (callee.type === 'Identifier' && typeof callee.name === 'string') {
    return (
      SKIPPED_CALL_IDENTIFIERS.has(callee.name) ||
      callee.name.startsWith('__vite') ||
      callee.name.startsWith('__VITE')
    )
  }
  if (callee.type === 'MemberExpression') {
    const obj = callee.object
    if (isAstNode(obj) && obj.type === 'Identifier' && obj.name === 'require') {
      return true
    }
    if (isAstNode(obj) && obj.type === 'MetaProperty') {
      return true
    }
  }
  return false
}

function isExcludedString(value: string): boolean {
  return (
    value.includes('__VITE_') ||
    value.includes('__vite_') ||
    value.includes('__ROLLUP_') ||
    value.includes('sourceMappingURL') ||
    value.includes('sourceURL')
  )
}

function isSafeStringReplacement(
  node: AstNode,
  parent: AstNode | null,
  grandparent: AstNode | null,
): boolean {
  if (parent === null) return false

  if (parent.type === 'ConditionalExpression' && parent.test !== node) {
    return true
  }

  if (parent.type === 'LogicalExpression' && (parent.left === node || parent.right === node)) {
    return true
  }

  if (parent.type === 'AssignmentExpression' && parent.right === node) {
    return true
  }

  if (
    parent.type === 'Property' &&
    grandparent?.type === 'ObjectExpression' &&
    parent.value === node &&
    parent.kind === 'init' &&
    !parent.shorthand &&
    !parent.method
  ) {
    return true
  }

  if (
    parent.type === 'Property' &&
    grandparent?.type === 'ObjectExpression' &&
    parent.key === node &&
    parent.kind === 'init' &&
    !parent.computed &&
    !parent.shorthand &&
    !parent.method &&
    typeof node.value === 'string' &&
    (node.value.startsWith('aria-') || node.value.startsWith('data-'))
  ) {
    return true
  }

  if (
    parent.type === 'CallExpression' &&
    Array.isArray(parent.arguments) &&
    parent.arguments.includes(node) &&
    !isSkippedCallTarget(parent.callee)
  ) {
    return true
  }

  if (
    parent.type === 'BinaryExpression' &&
    (parent.operator === '===' || parent.operator === '!==') &&
    (parent.left === node || parent.right === node)
  ) {
    return true
  }

  return false
}

const BLOCKED_SUBTREE_TYPES = new Set([
  'ImportDeclaration',
  'ImportExpression',
  'ExportAllDeclaration',
])

function walkAst(
  node: AstNode,
  parent: AstNode | null,
  grandparent: AstNode | null,
  allowCandidates: boolean,
  usedNames: Set<string>,
  candidates: StringCandidate[],
): void {
  if (node.type === 'Identifier' && typeof node.name === 'string') {
    usedNames.add(node.name)
    return
  }

  if (
    allowCandidates &&
    node.type === 'Literal' &&
    typeof node.value === 'string' &&
    !node.regex &&
    !node.bigint &&
    !isExcludedString(node.value) &&
    isSafeStringReplacement(node, parent, grandparent)
  ) {
    const computedKey = Boolean(
      parent?.type === 'Property' &&
        grandparent?.type === 'ObjectExpression' &&
        parent.key === node &&
        !parent.computed,
    )
    candidates.push({ start: node.start, end: node.end, value: node.value, computedKey })
    return
  }

  const nextAllowCandidates = allowCandidates && !BLOCKED_SUBTREE_TYPES.has(node.type)

  for (const [key, child] of Object.entries(node)) {
    if (key === 'type' || key === 'start' || key === 'end' || key === 'loc' || key === 'range') {
      continue
    }
    if (isAstNode(child)) {
      walkAst(child, node, parent, nextAllowCandidates, usedNames, candidates)
    } else if (Array.isArray(child)) {
      for (const item of child) {
        if (isAstNode(item)) {
          walkAst(item, node, parent, nextAllowCandidates, usedNames, candidates)
        }
      }
    }
  }
}

function findInsertOffset(program: AstNode): number {
  const body = program.body
  if (!Array.isArray(body)) return 0
  let offset = 0
  let inPrologue = true
  for (const stmt of body) {
    if (!isAstNode(stmt)) break
    const isPrologueDirective =
      inPrologue &&
      stmt.type === 'ExpressionStatement' &&
      (typeof stmt.directive === 'string' ||
        (isAstNode(stmt.expression) &&
          stmt.expression.type === 'Literal' &&
          typeof stmt.expression.value === 'string'))
    if (isPrologueDirective) {
      offset = stmt.end
      continue
    }
    inPrologue = false
    if (stmt.type === 'ImportDeclaration') {
      offset = stmt.end
      continue
    }
    break
  }
  return offset
}

function toJsStringLiteral(value: string): string {
  return JSON.stringify(value)
    .replace(/\u2028/g, '\\u2028')
    .replace(/\u2029/g, '\\u2029')
}

function isIdentPartChar(ch: string | undefined): boolean {
  return ch !== undefined && /[\p{ID_Continue}$]/u.test(ch)
}

function allocateIdentifier(usedNames: Set<string>, counter: { next: number }): string {
  while (true) {
    const candidate = `_s${counter.next++}`
    if (!usedNames.has(candidate)) {
      usedNames.add(candidate)
      return candidate
    }
  }
}

export function dedupeChunkStrings(
  code: string,
  parse: (input: string) => unknown,
): string | null {
  const ast = parse(code)
  if (!isAstNode(ast) || ast.type !== 'Program') return null

  const usedNames = new Set<string>()
  const candidates: StringCandidate[] = []
  walkAst(ast, null, null, true, usedNames, candidates)

  if (candidates.length < 2) return null

  const byValue = new Map<string, StringCandidate[]>()
  for (const candidate of candidates) {
    const list = byValue.get(candidate.value)
    if (list) list.push(candidate)
    else byValue.set(candidate.value, [candidate])
  }

  const bindings: Array<{ name: string; value: string }> = []
  const edits: Array<{ start: number; end: number; text: string }> = []
  const counter = { next: 0 }

  for (const [value, occurrences] of byValue) {
    if (occurrences.length < 2) continue
    const savings = Buffer.byteLength(value, 'utf8') * (occurrences.length - 1)
    if (savings < MIN_BYTE_SAVINGS) continue

    const name = allocateIdentifier(usedNames, counter)
    bindings.push({ name, value })

    for (const occ of occurrences) {
      if (occ.computedKey) {
        edits.push({ start: occ.start, end: occ.end, text: `[${name}]` })
        continue
      }
      const leadingSpace = occ.start > 0 && isIdentPartChar(code[occ.start - 1]) ? ' ' : ''
      const trailingSpace = occ.end < code.length && isIdentPartChar(code[occ.end]) ? ' ' : ''
      edits.push({
        start: occ.start,
        end: occ.end,
        text: `${leadingSpace}${name}${trailingSpace}`,
      })
    }
  }

  if (bindings.length === 0) return null

  const insertOffset = findInsertOffset(ast)
  const declBody = bindings.map((b) => `${b.name}=${toJsStringLiteral(b.value)}`).join(',')
  const needsLeadingSemi =
    insertOffset > 0 && code[insertOffset - 1] !== ';' && code[insertOffset - 1] !== '\n'
  const leadingNewline = insertOffset > 0 && code[insertOffset - 1] !== '\n' ? '\n' : ''
  const declEdit = {
    start: insertOffset,
    end: insertOffset,
    text: `${needsLeadingSemi ? ';' : ''}${leadingNewline}const ${declBody};\n`,
  }

  const sortedEdits = [declEdit, ...edits].sort((a, b) => a.start - b.start || a.end - b.end)

  const parts: string[] = []
  let cursor = 0
  for (const edit of sortedEdits) {
    if (edit.start < cursor) {
      throw new Error(`Overlapping string dedupe edit at ${edit.start} < ${cursor}`)
    }
    parts.push(code.slice(cursor, edit.start))
    parts.push(edit.text)
    cursor = edit.end
  }
  parts.push(code.slice(cursor))

  return parts.join('')
}

/** Deduplicate repeated static string literals per ESM app chunk so Terser can shrink them. */
export function chunkStringDedupePlugin(): Plugin {
  return {
    name: 'morrow:chunk-string-dedupe',
    apply: 'build',
    renderChunk(code, chunk, outputOptions) {
      if (outputOptions.format !== 'es' || outputOptions.sourcemap) return null
      if (!isProjectAppChunk(chunk)) return null
      const rewritten = dedupeChunkStrings(code, (input) => this.parse(input))
      if (rewritten === null) return null
      return { code: rewritten, map: null }
    },
  }
}
