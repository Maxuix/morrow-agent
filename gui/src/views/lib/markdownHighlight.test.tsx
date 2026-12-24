// @vitest-environment jsdom
import { cssLanguage } from '@codemirror/lang-css'
import { htmlLanguage } from '@codemirror/lang-html'
import {
  javascriptLanguage,
  jsxLanguage,
  tsxLanguage,
  typescriptLanguage,
} from '@codemirror/lang-javascript'
import { jsonLanguage } from '@codemirror/lang-json'
import { pythonLanguage } from '@codemirror/lang-python'
import { yamlLanguage } from '@codemirror/lang-yaml'
import { Language, LanguageSupport, ensureSyntaxTree, syntaxTree } from '@codemirror/language'
import { EditorState } from '@codemirror/state'
import { EditorView } from '@codemirror/view'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import { SourceView } from '../inspector/SourceView'
import { highlightSegments, languageForPath, supportedLanguage } from './markdownHighlight'

function nodeNames(code: string, language: Language): string[] {
  const state = EditorState.create({ doc: code, extensions: [language] })
  const tree = ensureSyntaxTree(state, code.length, 1000) ?? syntaxTree(state)
  const names: string[] = []
  tree.iterate({
    enter(node) {
      names.push(node.name)
    },
  })
  return names
}

afterEach(cleanup)

describe('languageForPath', () => {
  it.each([
    ['index.js', javascriptLanguage],
    ['src/entry.mjs', javascriptLanguage],
    ['CONFIG/CJS.CJS', javascriptLanguage],
    ['components/Card.jsx', jsxLanguage],
    ['src/app.ts', typescriptLanguage],
    ['src/esm.mts', typescriptLanguage],
    ['src/cjs.cts', typescriptLanguage],
    ['src/Panel.tsx', tsxLanguage],
    ['scripts/run.py', pythonLanguage],
    ['package.json', jsonLanguage],
    ['.github/workflows/ci.yaml', yamlLanguage],
    ['config.yml', yamlLanguage],
    ['public/index.html', htmlLanguage],
    ['legacy/page.htm', htmlLanguage],
    ['docs/page.xhtml', htmlLanguage],
    ['assets/logo.svg', htmlLanguage],
    ['styles/theme.css', cssLanguage],
  ])('maps %s to its read-only Language object', (path, expected) => {
    const lang = languageForPath(path)
    expect(lang).toBe(expected)
    expect(lang).toBeInstanceOf(Language)
    expect(lang).not.toBeInstanceOf(LanguageSupport)
  })

  it('maps markdown extensions to a read-only Language with embedded HTML and without editing extensions', () => {
    const md = languageForPath('docs/README.md')
    const markdown = languageForPath('DOCS/GUIDE.MARKDOWN')
    const upperMd = languageForPath('docs/dir.ts/CHANGELOG.MD')

    expect(md).not.toBeNull()
    expect(md).toBeInstanceOf(Language)
    expect(md).not.toBeInstanceOf(LanguageSupport)
    expect(md).toBe(markdown)
    expect(md).toBe(upperMd)
    expect(md?.name).toBe('markdown')

    const doc = [
      '# Heading',
      '',
      'Paragraph with <em data-kind="note">inline</em> HTML.',
      '',
      '<div class="card"><style>.a { color: red; }</style><script>const x = 1;</script></div>',
      '',
      '<span>hi</div>',
      '',
      '```ts',
      'const n = 1',
      '```',
      '',
    ].join('\n')
    const state = EditorState.create({ doc, extensions: [md!] })
    expect(state.languageDataAt('autocomplete', 1)).toEqual([])
    expect(state.languageDataAt('autocomplete', doc.indexOf('div') + 1)).toEqual([])
    expect(state.languageDataAt('commentTokens', 1)).toEqual([
      { block: { open: '<!--', close: '-->' } },
    ])

    const tree = ensureSyntaxTree(state, doc.length, 1000) ?? syntaxTree(state)
    const names = nodeNames(doc, md!)
    expect(names).toContain('ATXHeading1')
    expect(names).toContain('HTMLTag')
    expect(names).toContain('HTMLBlock')
    expect(names).toContain('FencedCode')
    expect(tree.resolveInner(doc.indexOf('em') + 1, 1).name).toBe('TagName')
    expect(tree.resolveInner(doc.indexOf('data-kind') + 1, 1).name).toBe('AttributeName')
    expect(tree.resolveInner(doc.indexOf('"note"') + 1, 1).name).toBe('AttributeValue')
    expect(tree.resolveInner(doc.indexOf('div') + 1, 1).name).toBe('TagName')
    expect(tree.resolveInner(doc.indexOf('class') + 1, 1).name).toBe('AttributeName')

    const cssNode = tree.resolveInner(doc.indexOf('color') + 1, 1)
    expect(cssNode.name).toBe('PropertyName')
    expect(cssNode.parent?.parent?.parent?.name).toBe('RuleSet')

    const jsNode = tree.resolveInner(doc.indexOf('x = 1'), 1)
    expect(jsNode.name).toBe('VariableDefinition')
    expect(jsNode.parent?.name).toBe('VariableDeclaration')

    const unmatchedClose = tree.resolveInner(doc.indexOf('<span>hi</div>') + '<span>hi</'.length + 1, 1)
    expect(unmatchedClose.name).toBe('TagName')
    expect(unmatchedClose.parent?.name).toBe('CloseTag')
  })

  it('returns null for unknown extensions or extensionless paths', () => {
    expect(languageForPath('Makefile')).toBeNull()
    expect(languageForPath('dir.ts/Makefile')).toBeNull()
    expect(languageForPath('notes.txt')).toBeNull()
    expect(languageForPath('main.rs')).toBeNull()
    expect(languageForPath('')).toBeNull()
  })

  it('preserves embedded JS/CSS in HTML and JSX/TS syntax in TSX', () => {
    const htmlNames = nodeNames(
      '<html><style>.a { color: red; }</style><script>const n = 1;</script></html>',
      languageForPath('index.html')!,
    )
    expect(htmlNames).toContain('TagName')
    expect(htmlNames).toContain('RuleSet')
    expect(htmlNames).toContain('VariableDeclaration')

    const tsxNames = nodeNames(
      'const View = (props: { name: string }) => <div data-id={props.name} />',
      languageForPath('View.tsx')!,
    )
    expect(tsxNames).toContain('TypeAnnotation')
    expect(tsxNames).toContain('JSXElement')
  })
})

describe('SourceView with read-only Language objects', () => {
  it('renders syntax-highlighted tokens and keeps selection, search, and line positioning', async () => {
    const code = 'const answer: number = 42\nconst label = "ok"\nexport default function App() { return <div /> }'
    const { container, rerender } = render(<SourceView value={code} path="src/App.tsx" line={2} />)

    const cm = container.querySelector('.cm-editor') as HTMLElement
    expect(cm).not.toBeNull()
    const view = EditorView.findFromDOM(cm)!
    expect(view.state.readOnly).toBe(true)
    expect(view.contentDOM.getAttribute('contenteditable')).toBe('false')
    expect(view.state.selection.main.head).toBe('const answer: number = 42\n'.length)

    await waitFor(() => {
      const styledTokens = cm.querySelectorAll('.cm-line span[class]')
      expect(styledTokens.length).toBeGreaterThan(0)
    })

    const mod = /Mac/.test(navigator.platform) ? { metaKey: true } : { ctrlKey: true }
    fireEvent.keyDown(view.contentDOM, { key: 'a', code: 'KeyA', ...mod })
    expect(view.state.selection.main.from).toBe(0)
    expect(view.state.selection.main.to).toBe(code.length)

    fireEvent.keyDown(view.contentDOM, { key: 'f', code: 'KeyF', ...mod })
    expect(await screen.findByRole('textbox', { name: /find/i })).toBeTruthy()

    rerender(
      <SourceView
        value={'# Heading\n<span class="note">body</span>\n'}
        path="docs/README.md"
        line={2}
      />,
    )
    await waitFor(() => {
      const tokens = Array.from(cm.querySelectorAll('.cm-line span[class]')).map(el => el.textContent)
      expect(tokens).toContain('span')
      expect(tokens).toContain('class')
      expect(tokens).toContain('"note"')
    })

    rerender(
      <SourceView
        value={'<style>.x { color: red; }</style>\n<script>const ok = true</script>\n'}
        path="public/index.html"
        line={2}
      />,
    )
    await waitFor(() => {
      const tokens = Array.from(cm.querySelectorAll('.cm-line span[class]')).map(el => el.textContent)
      expect(tokens).toContain('color')
      expect(tokens).toContain('const')
    })
  })
})

describe('highlightSegments and supportedLanguage', () => {
  it('detects supported fence languages case-insensitively and ignores whitespace', () => {
    for (const info of [
      'js',
      'javascript',
      'jsx',
      ' ts ',
      'TypeScript',
      'tsx',
      'py',
      'python',
      'json',
      'yaml',
      'yml',
      'html',
      'htm',
      'css',
      'md',
      'markdown',
    ]) {
      expect(supportedLanguage(info)).toBe(true)
    }
    expect(supportedLanguage('rust')).toBe(false)
    expect(supportedLanguage('')).toBe(false)
  })

  it('highlights all supported fenced code languages and returns null for unknown or empty input', () => {
    const cases: Array<[string, string, string]> = [
      ['js', 'const x = 1', 'tok-keyword'],
      ['javascript', 'const x = 1', 'tok-keyword'],
      ['jsx', 'const el = <Card />', 'tok-keyword'],
      ['ts', 'type Id = string', 'tok-keyword'],
      ['typescript', 'type Id = string', 'tok-keyword'],
      ['tsx', 'const el: JSX.Element = <div />', 'tok-keyword'],
      ['py', 'def greet(): return "hi"', 'tok-keyword'],
      ['python', 'def greet(): return "hi"', 'tok-keyword'],
      ['json', '{"enabled": true}', 'tok-atom'],
      ['yaml', 'name: morrow', 'tok-definition'],
      ['yml', 'name: morrow', 'tok-definition'],
      ['html', '<div class="box">ok</div>', 'tok-type'],
      ['htm', '<div class="box">ok</div>', 'tok-type'],
      ['css', '.box { color: red; }', 'tok-type'],
      ['md', '# Title\n~~old~~', 'tok-heading'],
      ['markdown', '# Title\n~~old~~', 'tok-strike'],
    ]

    for (const [info, code, expectedClass] of cases) {
      const segments = highlightSegments(code, info)
      expect(segments).not.toBeNull()
      expect(segments!.map(s => s.text).join('')).toBe(code)
      expect(segments!.some(s => s.className?.split(' ').includes(expectedClass))).toBe(true)
    }

    const mdFence = highlightSegments('# Title\n\n```ts\nconst x = 1\n```\n\n~~old~~', 'markdown')
    expect(mdFence).not.toBeNull()
    expect(mdFence!.some(s => s.className?.split(' ').includes('tok-heading'))).toBe(true)
    expect(mdFence!.some(s => s.className?.split(' ').includes('tok-strike'))).toBe(true)

    expect(highlightSegments('plain text', 'unknown')).toBeNull()
    expect(highlightSegments('', 'ts')).toBeNull()
  })
})
