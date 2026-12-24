import { useLayoutEffect, useRef, useState } from 'react'
import { EditorState, Compartment } from '@codemirror/state'
import { EditorView, drawSelection, keymap, lineNumbers, highlightSpecialChars } from '@codemirror/view'
import { search, searchKeymap } from '@codemirror/search'
import { standardKeymap } from '@codemirror/commands'
import { HighlightStyle, syntaxHighlighting } from '@codemirror/language'
import { tags } from '@lezer/highlight'
import { languageForPath } from '../lib/markdownHighlight'

const morrowEditorTheme = EditorView.theme({
  '&': {
    height: '100%',
    fontFamily: 'var(--font-mono)',
    fontSize: '12px',
    backgroundColor: 'var(--bg-base)',
    color: 'var(--text-primary)',
  },
  '.cm-scroller': {
    fontFamily: 'var(--font-mono)',
    lineHeight: '1.6',
    overflow: 'auto',
  },
  '.cm-content, .cm-search': {
    backgroundColor: 'var(--bg-base)',
    color: 'var(--text-primary)',
  },
  '.cm-panels, .cm-search input, .cm-search button': {
    background: 'var(--bg-raised)',
    color: 'var(--text-primary)',
  },
  '&.cm-focused .cm-selectionBackground, .cm-selectionBackground, ::selection': {
    backgroundColor: 'color-mix(in srgb, var(--accent) 32%, transparent)',
  },
  '.cm-searchMatch, .cm-searchMatch.cm-searchMatch-selected': {
    backgroundColor: 'color-mix(in srgb, var(--status-blocked) 32%, transparent)',
    outline: '1px solid var(--status-blocked)',
  },
  '.cm-gutters': {
    backgroundColor: 'var(--bg-raised)',
    color: 'var(--text-secondary)',
    borderRight: '1px solid var(--border-subtle)',
  },
  '.cm-activeLine': {
    backgroundColor: 'color-mix(in srgb, var(--text-primary) 4%, transparent)',
  },
  '.cm-activeLineGutter': {
    backgroundColor: 'color-mix(in srgb, var(--text-primary) 6%, transparent)',
    color: 'var(--text-primary)',
  },
})

const sourceHighlighting = syntaxHighlighting(HighlightStyle.define([
  {tag: [tags.keyword, tags.operatorKeyword], color: 'color-mix(in srgb, var(--accent) 65%, var(--text-primary))'},
  {tag: [tags.propertyName, tags.tagName, tags.attributeName], color: 'color-mix(in srgb, var(--accent) 65%, var(--text-primary))'},
  {tag: [tags.string, tags.regexp], color: 'color-mix(in srgb, var(--status-completed) 65%, var(--text-primary))'},
  {tag: [tags.number, tags.bool, tags.typeName], color: 'color-mix(in srgb, var(--status-blocked) 65%, var(--text-primary))'},
  {tag: tags.comment, color: 'var(--text-secondary)', fontStyle: 'italic'},
]))

export function SourceView({
  value,
  path,
  line,
  label,
}: {
  value: string
  path?: string | null
  line?: number
  label?: string
}) {
  const container = useRef<HTMLDivElement>(null)
  const currentView = useRef<EditorView | null>(null)
  const [language] = useState(() => new Compartment())
  useLayoutEffect(() => {
    if (!container.current) return
    // The file inspector only reads snapshots. Install the extensions it
    // exposes without pulling in the editable CodeMirror setup.
    const view = new EditorView({
      parent: container.current,
      extensions: [
        EditorState.readOnly.of(true),
        EditorView.editable.of(false),
        EditorView.contentAttributes.of({ tabindex: '0' }),
        drawSelection(),
        highlightSpecialChars(),
        lineNumbers(),
        search(),
        keymap.of([...standardKeymap, ...searchKeymap]),
        morrowEditorTheme,
        sourceHighlighting,
        language.of([]),
      ],
    })
    currentView.current = view
    return () => {
      currentView.current = null
      view.destroy()
    }
  }, [language])

  useLayoutEffect(() => {
    currentView.current?.dispatch({
      effects: language.reconfigure(path ? languageForPath(path) ?? [] : []),
    })
  }, [language, path])

  useLayoutEffect(() => {
    const view = currentView.current
    if (view && view.state.doc.toString() !== value) {
      view.dispatch({ changes: { from: 0, to: view.state.doc.length, insert: value } })
    }
  }, [value])

  useLayoutEffect(() => {
    const view = currentView.current
    if (!view || line === undefined) return
    const index = Math.min(Math.max(line, 1), view.state.doc.lines)
    const position = view.state.doc.line(index).from
    view.dispatch({
      selection: { anchor: position },
      effects: EditorView.scrollIntoView(position, { y: 'center' }),
    })
  }, [line, label, value])

  return <div ref={container} className="source-view min-h-0 min-w-0 flex-1 overflow-hidden" data-source-view />
}
