import { FileDownload } from './FileDownload'
import { retryableLazy } from "../../components/retryableLazy"
import { Suspense, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react"
import { classifyApiError, type ApiClient } from "../../api/client"
import type { TaskArtifactContentWire, WorkspaceFileEntryWire } from "../../api/types"
import { inspectorResourceKey, useInspectorResource } from "../../state/inspectorResources"
// 工作区文件不走 useInspectorResource：编辑缓冲区自己持有信息、基线版本与草稿。
import type { FileTarget, InspectorStore } from "../../state/inspector"
import {
  FileBufferStore,
  type FileBuffer,
  type FileScope,
} from "../../state/fileBuffer"
import type { DirtyGuard } from "../../state/navigation"
import { CopyButton } from "../ChatMessage"
import { MarkdownBody } from "../lib/MarkdownBody"
import { buttonClass, fieldClass } from "../management/styles"
import { EvidenceSourceBar, formatReadSummary, handleEvidenceRefreshKeyDown, idEntries, shortId } from "./EvidenceSourceBar"
import {
  BinaryPreview,
  exceedsPixelBudget,
} from "./FilePreview"
import type { InspectorBodyProps } from "./InspectorBodyProps"
// 只读查看器是按需 chunk：打开文本文件时才加载 CodeMirror。

const SourceView = retryableLazy(() =>
  import("./SourceView").then(module => ({ default: module.SourceView })),
)

/** Directory of a viewed document; its relative links resolve there, never at the root. */
function documentDirectory(path: string | null | undefined): string | undefined {
  if (path === null || path === undefined || !path.includes("/")) return undefined
  return path.slice(0, path.lastIndexOf("/"))
}

function selectorParams(target: InspectorBodyProps["target"]) {
  return {
    task_run_id: target?.taskRunId,
    workflow_run_id: target?.workflowRunId,
    node_run_id: target?.nodeRunId,
  }
}

function formatWorkspaceFileTitle(path: string): string {
  return path ? `当前文件 · ${path}` : "当前文件"
}

function formatArtifactTitle(name: string, isDiff: boolean): string {
  return isDiff ? `历史差异 · ${name}` : `交付快照 · ${name}`
}

function explainWorkspaceFailure(buffer: FileBuffer, triedOriginalPath: string | null): string {
  const err = buffer.loadError ?? "读取失败"
  const failure = buffer.loadFailure
  if (triedOriginalPath !== null && failure?.stage === "info" && failure.category === "not_found") {
    return `文件缺失：已尝试「${triedOriginalPath}」与「${buffer.path}」，均不存在（${err}）。`
  }
  if (failure?.stage === "content") {
    if (failure.category === "forbidden") return `路径已存在，但权限受限，无法读取正文：${err}`
    if (failure.code === "too_large" || /超出|上限|过大|too large|limit|exceed/i.test(err)) {
      return `路径已存在，正文超出只读预览上限：${err}`
    }
    return `路径已存在，正文读取失败：${err}`
  }
  if (failure?.category === "not_found") {
    return `文件不存在或已被移除：${err}`
  }
  if (failure?.category === "forbidden") {
    return `权限受限，无法读取此文件：${err}`
  }
  if (failure?.code === "too_large" || /超出|上限|过大|too large|limit|exceed/i.test(err)) {
    return `文件超出只读预览上限：${err}`
  }
  return err
}

function explainArtifactFailure(error: string, code: string | null, category: ReturnType<typeof classifyApiError>): string {
  if (category === "not_found") return `历史文件记录缺失或已清理：${error}`
  if (category === "forbidden") return `权限受限，无法读取历史文件：${error}`
  if (code === "too_large" || /超出|上限|过大|too large|limit|exceed/i.test(error)) {
    return `历史文件内容超出查看上限：${error}`
  }
  return error
}

function FileBar({
  title, copyPath, mode, target, status, loading, error, hasData, at, onRefresh, onOpenCurrent, artifactId,
}: {
  title: string; copyPath?: string; mode: string; target?: InspectorBodyProps["target"]; status: string | null
  loading: boolean; error: string | null; hasData: boolean; at: number | null
  onRefresh?: () => void; onOpenCurrent?: () => void; artifactId?: string
}) {
  const pinnedScope = target?.nodeRunId ? `节点 ${shortId(target.nodeRunId)}`
    : target?.workflowRunId ? `工作流 ${shortId(target.workflowRunId)}`
    : target?.taskRunId ? `任务 ${shortId(target.taskRunId)}`
    : artifactId ? `快照 ${shortId(artifactId)}` : ""
  const ids = idEntries([
    ["路径", copyPath ?? target?.path ?? title],
    ["来源", target?.nodeRunId ? "工作流节点" : target?.workflowRunId ? "工作流" : target?.taskRunId ? "任务" : artifactId ? "交付快照" : "当前工作区"],
    ["产物 ID", artifactId],
    ["节点 ID", target?.nodeRunId],
    ["工作流 ID", target?.workflowRunId],
    ["任务 ID", target?.taskRunId],
  ])
  return (
    <div className="shrink-0">
      <EvidenceSourceBar
        title={title} mode={mode} scope={pinnedScope} ids={ids}
        status={target?.line !== undefined ? `${status ? `${status} · ` : ""}第 ${target.line} 行` : status}
        verification={error ? "读取失败" : hasData ? "已核对" : "读取中"}
        read={formatReadSummary(loading, error, Boolean(error && hasData), hasData, at)}
        stale={Boolean(error)} hasError={Boolean(error)} loading={loading} onRefresh={onRefresh}
      />
      {(copyPath || onOpenCurrent) && (
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-subtle bg-base px-3 py-1.5 text-xs sm:px-4">
          {copyPath ? (
            <span className="min-w-0 flex-1 truncate font-mono text-secondary" title={copyPath}>{copyPath}</span>
          ) : <span />}
          <div className="flex shrink-0 items-center gap-1.5">
            {copyPath && <CopyButton text={copyPath} label="复制路径" />}
            {onOpenCurrent && (
              <button type="button" className={buttonClass} onClick={onOpenCurrent}>查看当前文件</button>
            )}
          </div>
        </div>
      )}
    </div>
  )
}

function FileReturnActions({ inspectorStore }: { inspectorStore?: InspectorStore }) {
  if (!inspectorStore) return null
  return (
    <div className="flex flex-wrap gap-2">
      <button type="button" className={buttonClass} onClick={() => inspectorStore.openInspectorTab("changes")}>
        返回代码变更
      </button>
      <button type="button" className={buttonClass} onClick={() => inspectorStore.openInspectorTab("artifacts")}>
        查看任务产物
      </button>
      <button type="button" className={buttonClass} onClick={() => inspectorStore.openInspectorTab("file", {})}>
        重选文件
      </button>
    </div>
  )
}

const bodyColCls = "flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden"
const fileSectionCls = "flex h-full min-h-0 flex-col overflow-hidden"

function Unavailable({ message }: { message: string }) {
  return (
    <section className="flex h-full flex-col overflow-y-auto" aria-label="文件" data-inspector-kind="file">
      <h2 className="px-4 pt-4 pb-2 text-xs font-medium tracking-wide text-secondary">文件</h2>
      <p className="px-4 pb-4 text-sm text-secondary">{message}</p>
    </section>
  )
}

function FileEmptyPicker({ client, inspectorStore, onOpenFile }: {
  client?: ApiClient
  inspectorStore?: InspectorStore
  onOpenFile?: (target: FileTarget) => void
}) {
  const [pathInput, setPathInput] = useState("")
  const [entries, setEntries] = useState<WorkspaceFileEntryWire[] | null>(null)
  const [treeLoading, setTreeLoading] = useState(false)
  const [treeError, setTreeError] = useState<string | null>(null)

  const openPath = (rawPath: string) => {
    const trimmed = rawPath.trim()
    if (!trimmed) return
    const target: FileTarget = { kind: "workspace", path: trimmed }
    if (onOpenFile) onOpenFile(target)
    else if (inspectorStore) void inspectorStore.openFile(target)
  }

  const loadWorkspaceFiles = async () => {
    if (!client || treeLoading) return
    setTreeLoading(true)
    setTreeError(null)
    try {
      const result = await client.workspaceFileTree(".")
      setEntries(result.entries.filter(item => item.kind === "file").slice(0, 20))
    } catch (err) {
      setTreeError(err instanceof Error ? err.message : "文件列表读取失败")
    } finally {
      setTreeLoading(false)
    }
  }

  return (
    <section className="flex h-full flex-col gap-3 overflow-y-auto p-4 text-sm" aria-label="文件" data-inspector-kind="file">
      <div>
        <h2 className="text-xs font-medium tracking-wide text-secondary">当前文件 · 只读</h2>
        <p className="mt-2 font-medium text-primary">未选择文件。</p>
        <p className="mt-1 text-xs text-secondary">
          从对话回复或变更列表中点击文件即可直接定位；也可以在此输入路径、浏览文件或返回来源列表。
        </p>
      </div>
      {inspectorStore && (
        <div className="flex flex-wrap gap-2">
          <button type="button" className={buttonClass} onClick={() => inspectorStore.openInspectorTab("changes")}>
            返回代码变更
          </button>
          <button type="button" className={buttonClass} onClick={() => inspectorStore.openInspectorTab("artifacts")}>
            查看任务产物
          </button>
        </div>
      )}
      {(onOpenFile || inspectorStore) && (
        <form
          className="flex flex-wrap gap-2"
          onSubmit={event => {
            event.preventDefault()
            openPath(pathInput)
          }}
        >
          <input
            type="text"
            aria-label="输入工作区文件路径"
            placeholder="输入工作区相对路径，如 src/app.py"
            className={`${fieldClass} min-w-0 flex-1`}
            value={pathInput}
            onChange={event => setPathInput(event.target.value)}
          />
          <button type="submit" className={buttonClass} disabled={pathInput.trim() === ""}>
            打开文件
          </button>
        </form>
      )}
      {client && (onOpenFile || inspectorStore) && (
        <div className="space-y-2">
          <button type="button" className={buttonClass} disabled={treeLoading} onClick={() => void loadWorkspaceFiles()}>
            {treeLoading ? "读取中…" : "浏览工作区文件"}
          </button>
          {treeError && <p role="status" className="text-xs text-failed">{treeError}</p>}
          {entries && entries.length === 0 && <p className="text-xs text-secondary">当前目录没有可展示的文件。</p>}
          {entries && entries.length > 0 && (
            <ul className="space-y-1" aria-label="工作区文件列表">
              {entries.map(entry => (
                <li key={entry.path}>
                  <button
                    type="button"
                    className="w-full rounded-[8px] border border-subtle px-2.5 py-1.5 text-left font-mono text-xs hover:border-accent"
                    onClick={() => openPath(entry.path)}
                  >
                    {entry.path}
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </section>
  )
}

/** 文件面板只读：Markdown 排版，其余文本直接展示高亮源码。 */
function WorkspaceTextBody({ buffer, line, onOpenFile }: {
  buffer: FileBuffer
  line?: number
  onOpenFile?: (target: FileTarget) => void
}) {
  if (buffer.loading && buffer.loadedRevision === null) {
    return <p role="status" className="p-4 text-sm text-secondary">正在读取正文…</p>
  }
  return /\.(md|markdown)$/i.test(buffer.path) ? (
    <div className="min-h-0 flex-1 overflow-auto px-4 py-3">
      <MarkdownBody text={buffer.loadedText} onOpenFile={onOpenFile}
        basePath={documentDirectory(buffer.path)} />
    </div>
  ) : (
    <Suspense fallback={<p role="status" className="p-4 text-sm text-secondary">正在加载源码…</p>}>
      <SourceView value={buffer.loadedText} path={buffer.path} line={line} />
    </Suspense>
  )
}

/** 历史 Artifact 的只读正文；与当前工作区文件清晰区分。 */
function ArtifactBody({
  active,
  client,
  workspaceId,
  sessionId,
  artifactId,
  target,
  params,
  onOpenFile,
  inspectorStore,
}: {
  active: boolean
  client: ApiClient
  workspaceId: string
  sessionId: string
  artifactId: string
  target?: InspectorBodyProps["target"]
  params: ReturnType<typeof selectorParams>
  onOpenFile?: (target: FileTarget) => void
  inspectorStore?: InspectorStore
}) {
  const resource = useInspectorResource<TaskArtifactContentWire>(
    inspectorResourceKey("task-artifact-content", workspaceId, sessionId, {
      artifact_id: artifactId,
      ...params,
    }),
    () => client.taskArtifactContent(workspaceId, sessionId, artifactId, params),
    active,
  )
  const [imageTooLarge, setImageTooLarge] = useState(false)
  const isMarkdown =
    resource.data?.preview === "text" && /\.(md|markdown)$/i.test(resource.data.name)
  const displayName = resource.data?.path ?? target?.path ?? target?.label ?? artifactId
  const isDiff = resource.data?.mime === "text/x-diff" ||
    /\.(diff|patch)$/i.test(resource.data?.name ?? target?.label ?? "") ||
    resource.data?.content?.startsWith("@@ ") === true
  const currentFilePath = target?.path ?? resource.data?.path ?? undefined
  const artifactErrorMessage = resource.error
    ? (/不存在|未找到|404|not found/i.test(resource.error)
      ? explainArtifactFailure(resource.error, null, "not_found")
      : /权限|拒绝|禁止|403|forbidden/i.test(resource.error)
        ? explainArtifactFailure(resource.error, null, "forbidden")
        : explainArtifactFailure(resource.error, null, "unknown"))
    : null
  return (
    <section className={fileSectionCls} aria-label="文件" data-inspector-kind="file" onKeyDown={event => handleEvidenceRefreshKeyDown(event, () => void resource.reload())}>
      <FileBar
        title={formatArtifactTitle(displayName, isDiff)}
        copyPath={displayName}
        mode={isDiff ? "历史差异 · 只读" : "交付快照 · 只读"}
        target={target}
        status={null}
        loading={resource.loading}
        error={resource.error}
        hasData={Boolean(resource.data)}
        at={resource.lastUpdatedAt}
        onRefresh={() => void resource.reload()}
        onOpenCurrent={currentFilePath && onOpenFile ? () => onOpenFile({ kind: "workspace", path: currentFilePath }) : undefined}
        artifactId={artifactId}
      />
      {resource.data && !resource.error && <FileDownload key={artifactId} name={resource.data.name}
        read={() => client.taskArtifactBytes(workspaceId, sessionId, artifactId, params)} />}
      <div className={bodyColCls}>
        {resource.loading && resource.data === null && (
          <p role="status" className="p-4 text-sm text-secondary">正在读取产物正文…</p>
        )}
        {artifactErrorMessage && (
          <div className="space-y-2 p-4">
            <p role="alert" className="text-sm text-failed">{artifactErrorMessage}</p>
            <FileReturnActions inspectorStore={inspectorStore} />
          </div>
        )}

        {resource.data !== null &&
          resource.data.content_kind === "text" &&
          !isMarkdown && (
            <div className={bodyColCls}>
              <Suspense
                fallback={<p role="status" className="p-4 text-sm text-secondary">正在加载只读查看器…</p>}
              >
                <SourceView
                  value={resource.data.content ?? ""}
                  path={resource.data.path ?? resource.data.name}
                  line={target?.line}
                />
              </Suspense>
            </div>
          )}
        {resource.data !== null && isMarkdown && (
          <div className="min-h-0 flex-1 overflow-auto px-4 py-3">
            <MarkdownBody
              text={resource.data.content ?? ""}
              onOpenFile={onOpenFile}
              basePath={documentDirectory(resource.data.path ?? resource.data.name)}
              historical
            />
          </div>
        )}
        {resource.data !== null &&
          resource.data.content_kind !== "text" &&
          (resource.data.preview === "image" || resource.data.preview === "pdf") &&
          (client.tokenless ? (
            resource.data.preview === "image" ? (
              !imageTooLarge ? (
                <img
                  src={client.taskArtifactDownloadUrl(workspaceId, sessionId, artifactId, params)}
                  alt={resource.data.name}
                  data-artifact-preview="image"
                  onLoad={event => {
                    const node = event.currentTarget
                    if (exceedsPixelBudget(node.naturalWidth, node.naturalHeight)) {
                      setImageTooLarge(true)
                    }
                  }}
                  style={{ maxWidth: "100%", flex: "1 1 auto", minHeight: 0, objectFit: "contain" }}
                />
              ) : (
                <p role="status" className="p-4 text-sm text-secondary">
                  图片过大，请下载查看。
                </p>
              )
            ) : (
              <iframe
                title="PDF 预览"
                data-artifact-preview="pdf"
                src={client.taskArtifactDownloadUrl(workspaceId, sessionId, artifactId, params)}
                style={{ width: "100%", flex: "1 1 auto", minHeight: 0, border: "1px solid var(--border-subtle)", borderRadius: "var(--radius-sm)" }}
              />
            )
          ) : (
            <p role="status" className="p-4 text-sm text-secondary">
              当前无法预览，请下载查看。
            </p>
          ))}
        {resource.data !== null && resource.data.preview === "binary" && (
          <p role="status" className="p-4 text-sm text-secondary">此文件暂不支持文本预览。</p>
        )}
        {resource.data?.truncated === true && (
          <p role="status" className="border-t border-subtle px-4 py-2 text-xs text-secondary">
            内容已超出单次查看上限并被截断；仅展示前段内容。
          </p>
        )}
      </div>
    </section>
  )
}

/** 离开确认：保存 / 放弃 / 取消。保存失败时留在原文件，绝不静默丢草稿。 */
function LeaveConfirm({
  paths,
  busy,
  error,
  onSave,
  onDiscard,
  onCancel,
}: {
  paths: string[]
  busy: boolean
  error: string | null
  onSave: () => void
  onDiscard: () => void
  onCancel: () => void
}) {
  return (
    <div
      role="dialog"
      aria-label="未保存的文件"
      className="space-y-2 rounded-[8px] border border-subtle bg-raised p-3"
    >
      <p className="text-sm">有未保存的文件草稿：</p>
      <ul className="list-disc pl-5 text-xs text-secondary">
        {paths.slice(0, 5).map(path => <li key={path} className="break-all">{path}</li>)}
        {paths.length > 5 && <li>以及另外 {paths.length - 5} 个文件</li>}
      </ul>
      {error !== null && <p role="alert" className="text-xs text-failed">{error}</p>}
      <div className="flex flex-wrap gap-2">
        <button type="button" className={buttonClass} disabled={busy} onClick={onSave}>
          {busy ? "保存中…" : "保存并继续"}
        </button>
        <button type="button" className={buttonClass} disabled={busy} onClick={onDiscard}>
          放弃草稿并继续
        </button>
        <button type="button" className={buttonClass} disabled={busy} onClick={onCancel}>
          取消
        </button>
      </div>
    </div>
  )
}

/** 一次只显示当前选中的一个文件；编辑缓冲区按面板存活期保留。 */
function FilePanel({
  target,
  active,
  client,
  workspaceId,
  sessionId,
  onOpenFile,
  fileBuffers,
  inspectorStore,
  registerGuard,
}: InspectorBodyProps & { client: ApiClient; workspaceId: string; sessionId: string }) {
  const path = target?.path
  const artifactId = target?.artifactId
  const scope = useMemo<FileScope>(() => ({ workspaceId, sessionId }), [workspaceId, sessionId])
  const subscription = fileBuffers?.subscribe
  const version = useSyncExternalStore(
    subscription ?? (() => () => {}),
    fileBuffers?.getVersion ?? (() => 0),
  )
  void version
  // 先按完整候选路径读取真实文件；只有路径查询明确返回“文件不存在”时，才把
  // “:行号”后缀解释掉再试一次。其他错误、正文失败与过时响应均不触发回退。
  const [candidate, setCandidate] = useState(path)
  const [triedOriginalPath, setTriedOriginalPath] = useState<string | null>(null)
  const activeRequestIdRef = useRef<string | null>(null)
  useEffect(() => {
    setCandidate(path)
    setTriedOriginalPath(null)
    activeRequestIdRef.current = null
  }, [path, target?.fallbackPath, target?.line, artifactId, workspaceId, sessionId])
  const buffer = artifactId === undefined && candidate !== undefined && fileBuffers
    ? fileBuffers.buffer(scope, candidate)
    : null

  const [pending, setPending] = useState<{ resolve: (allowed: boolean) => void } | null>(null)
  const [leaveBusy, setLeaveBusy] = useState(false)
  const [leaveError, setLeaveError] = useState<string | null>(null)

  useEffect(() => {
    if (!active || artifactId !== undefined || candidate === undefined || fileBuffers === undefined) {
      activeRequestIdRef.current = null
      return
    }
    const promise = fileBuffers.load(scope, candidate)
    activeRequestIdRef.current = fileBuffers.buffer(scope, candidate).requestId ?? null
    void promise
  }, [active, artifactId, candidate, scope, fileBuffers])

  const canFallback =
    artifactId === undefined &&
    path !== undefined &&
    candidate === path &&
    target?.fallbackPath !== undefined &&
    target.fallbackPath !== "" &&
    candidate !== target.fallbackPath

  useEffect(() => {
    if (!canFallback || target?.fallbackPath === undefined || buffer === null) return
    if (buffer.loading) return
    const failure = buffer.loadFailure
    if (
      failure !== null &&
      failure !== undefined &&
      failure.requestId === activeRequestIdRef.current &&
      failure.stage === "info" &&
      failure.category === "not_found"
    ) {
      setTriedOriginalPath(path ?? null)
      setCandidate(target.fallbackPath)
    }
  }, [canFallback, buffer, path, target?.fallbackPath])

  const requestLeave = useMemo(() => {
    return () => {
      if (!fileBuffers || !fileBuffers.hasDirty()) return Promise.resolve(true)
      return new Promise<boolean>(resolve => {
        setLeaveError(null)
        setPending({ resolve })
      })
    }
  }, [fileBuffers])

  useEffect(() => {
    if (!inspectorStore) return
    return inspectorStore.setLeaveConfirm(requestLeave)
  }, [inspectorStore, requestLeave])

  useEffect(() => {
    if (!registerGuard || !fileBuffers) return
    const guard: DirtyGuard = {
      isDirty: () => fileBuffers.hasDirty(),
      confirmLeave: requestLeave,
    }
    return registerGuard(guard)
  }, [registerGuard, fileBuffers, requestLeave])

  const settle = (allowed: boolean) => {
    const target_ = pending
    setPending(null)
    setLeaveError(null)
    target_?.resolve(allowed)
  }

  const saveAll = async () => {
    if (!fileBuffers) return
    setLeaveBusy(true)
    try {
      const dirty = fileBuffers.dirtyBuffers()
      for (const item of dirty) {
        await fileBuffers.save({ workspaceId: item.workspaceId, sessionId: item.sessionId }, item.path)
      }
      const remaining = fileBuffers.dirtyBuffers()
      if (remaining.length > 0) {
        setLeaveError(`仍有未保存或未核对的草稿：${remaining.map(item => item.path).join("、")}`)
        return
      }
      settle(true)
    } finally {
      setLeaveBusy(false)
    }
  }

  const discardAll = () => {
    if (fileBuffers) {
      for (const item of fileBuffers.dirtyBuffers()) {
        fileBuffers.discardDraft({ workspaceId: item.workspaceId, sessionId: item.sessionId }, item.path)
      }
    }
    settle(true)
  }

  if (artifactId !== undefined) {
    return (
      <ArtifactBody
        active={active}
        client={client}
        workspaceId={workspaceId}
        sessionId={sessionId}
        artifactId={artifactId}
        target={target}
        params={selectorParams(target)}
        onOpenFile={onOpenFile}
        inspectorStore={inspectorStore}
      />
    )
  }

  const file = buffer?.info ?? null
  const displayPath = buffer?.path ?? path ?? ""
  const statusLabel = buffer?.loading ? "读取中" : buffer?.loadError ? "读取失败" : file && !file.text ? "非文本文件" : null
  const retryLoad = () => {
    if (!fileBuffers || !buffer) return
    const nextPath = path ?? buffer.path
    if (triedOriginalPath !== null && nextPath !== candidate) { setTriedOriginalPath(null); setCandidate(nextPath); return }
    const p = fileBuffers.load(scope, buffer.path)
    activeRequestIdRef.current = fileBuffers.buffer(scope, buffer.path).requestId ?? null
    void p
  }
  return (
    <section className={fileSectionCls} aria-label="文件" data-inspector-kind="file" onKeyDown={event => handleEvidenceRefreshKeyDown(event, fileBuffers && buffer ? retryLoad : undefined)}>
      <FileBar
        title={formatWorkspaceFileTitle(displayPath)}
        copyPath={displayPath}
        mode="当前文件 · 只读"
        target={target ? { ...target, path: displayPath } : undefined}
        status={statusLabel}
        loading={Boolean(buffer?.loading)}
        error={buffer?.loadError ?? null}
        hasData={Boolean(buffer?.loadedRevision || (file && !file.text))}
        at={null}
        onRefresh={fileBuffers && buffer ? retryLoad : undefined}
      />
      {file && !buffer?.loadError && <FileDownload key={displayPath} label="下载当前文件" name={displayPath}
        read={() => client.workspaceFileBytes(displayPath)} />}
      <div className={bodyColCls}>
        {pending !== null && fileBuffers && (
          <LeaveConfirm
            paths={fileBuffers.dirtyBuffers().map(item => item.path)}
            busy={leaveBusy}
            error={leaveError}
            onSave={() => void saveAll()}
            onDiscard={discardAll}
            onCancel={() => settle(false)}
          />
        )}
        {!fileBuffers && (
          <p role="status" className="p-4 text-sm text-secondary">当前无法编辑。</p>
        )}
        {fileBuffers && buffer !== null && buffer.loadError !== null && !buffer.loading && (
          <div className="space-y-2 p-4">
            <p role="alert" className="text-sm text-failed">
              {explainWorkspaceFailure(buffer, triedOriginalPath)}
            </p>
            <FileReturnActions inspectorStore={inspectorStore} />
          </div>
        )}
        {fileBuffers && buffer !== null && buffer.loadError === null && (
          file === null ? (
            <p role="status" className="p-4 text-sm text-secondary">正在读取文件…</p>
          ) : file.text ? (
            <WorkspaceTextBody
              buffer={buffer}
              line={target?.line}
              onOpenFile={onOpenFile}
            />
          ) : (
            <BinaryPreview client={client} info={file} path={buffer.path} />
          )
        )}
      </div>
    </section>
  )
}

/**
 * “文件”标签：一次只显示当前选中的一个文件。定位来自 InspectorTarget，
 * 加载按 workspace/session/target 的键隔离，快速切换或切会话时旧响应不会
 * 回填。当前工作区与历史 Artifact 均只读展示。
 */
export function FileInspector(props: InspectorBodyProps) {
  const { client, workspaceId, sessionId, target, fileBuffers } = props
  // 外壳未提供共享缓冲区时（例如独立挂载本面板）自建一份，行为保持一致：
  // 草稿仍然只活在这个挂载期内。
  const [ownBuffers] = useState(() =>
    fileBuffers === undefined && client !== undefined ? new FileBufferStore(client) : null,
  )
  const buffers = fileBuffers ?? ownBuffers ?? undefined
  if (!client || !workspaceId || !sessionId) {
    return <Unavailable message="文件需要在已选定的会话中查看。" />
  }
  if (target?.path === undefined && target?.artifactId === undefined) {
    return (
      <FileEmptyPicker
        client={client}
        inspectorStore={props.inspectorStore}
        onOpenFile={props.onOpenFile}
      />
    )
  }
  return (
    <FilePanel
      {...props}
      fileBuffers={buffers}
      client={client}
      workspaceId={workspaceId}
      sessionId={sessionId}
    />
  )
}
