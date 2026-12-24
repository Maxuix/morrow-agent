export function WorkflowToolbar({
  name,
  libraryOpen,
  inspectorOpen,
  disabled,
  showName = true,
  showLibraryToggle = true,
  inspectorLabel,
  onNameChange,
  onToggleLibrary,
  onToggleInspector,
}: {
  name: string
  libraryOpen: boolean
  inspectorOpen: boolean
  disabled: boolean
  showName?: boolean
  showLibraryToggle?: boolean
  inspectorLabel?: string
  onNameChange: (name: string) => void
  onToggleLibrary: () => void
  onToggleInspector: () => void
  onArrange?: () => void
}) {
  return (
    <header className="workflow-canvas-toolbar" aria-label="流程画布工具栏">
      {showLibraryToggle && (
        <button
          type="button"
          className="editor-button workflow-library-toggle"
          aria-controls="workflow-library"
          aria-expanded={libraryOpen}
          onClick={onToggleLibrary}
        >
          {libraryOpen ? '收起目录' : '打开目录'}
        </button>
      )}
      {showName && (
        <label className="workflow-name-field">
          <span>工作流名称</span>
          <input
            aria-label="工作流名称"
            className="editor-input"
            value={name}
            disabled={disabled}
            maxLength={128}
            onChange={event => onNameChange(event.target.value)}
          />
        </label>
      )}
      <button
        type="button"
        className="editor-button workflow-inspector-toggle"
        aria-controls="workflow-step-inspector"
        aria-expanded={inspectorOpen}
        onClick={onToggleInspector}
      >
        {inspectorLabel ?? (inspectorOpen ? '返回步骤列表' : '步骤详情')}
      </button>
    </header>
  )
}
