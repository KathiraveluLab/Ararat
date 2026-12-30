import { useCallback, useEffect, useMemo, useReducer, useRef, useState } from 'react'
import { WorkflowCanvas } from './canvas/WorkflowCanvas'
import { DocumentSession } from './document/adapter'
import type { EditRequest } from './domain/edits'
import type { NodeKey } from './domain/workflow'
import { Inspector } from './Inspector'

const reference = 'multisource_fusion.yaml'
const message = (error: unknown) => error instanceof Error ? error.message : String(error)

interface OpenFile { id: number; name: string; session: DocumentSession }

export function App() {
  const [file, setFile] = useState<OpenFile>()
  const [notice, setNotice] = useState<string>()

  const open = useCallback(async (name: string, read: () => Promise<ArrayBuffer>) => {
    try {
      const session = new DocumentSession(new Uint8Array(await read()))
      setFile(current => ({ id: (current?.id ?? 0) + 1, name, session }))
      setNotice(undefined)
    } catch (error) {
      setNotice(`${name} was not opened. ${message(error)}`)
    }
  }, [])

  const openReference = useCallback(() => open(reference, async () => {
    const response = await fetch(import.meta.env.BASE_URL + 'workflows/' + reference)
    if (!response.ok) throw new Error('The bundled workflow could not be loaded')
    return response.arrayBuffer()
  }), [open])

  useEffect(() => { void openReference() }, [openReference])

  if (!file) return notice ? <p role="alert">{notice}</p> : <p>Loading workflow</p>
  return (
    <Studio key={file.id} file={file} notice={notice} setNotice={setNotice} onReset={openReference}
      onImport={selected => open(selected.name, () => selected.arrayBuffer())} />
  )
}

function Studio({ file: { name, session }, notice, setNotice, onImport, onReset }: {
  file: OpenFile
  notice?: string
  setNotice: (notice?: string) => void
  onImport: (file: File) => void
  onReset: () => void
}) {
  // The session is the only mutable workflow state. Its revision drives every derived value below.
  const [, refresh] = useReducer((count: number) => count + 1, 0)
  const { revision, readOnlyReasons, changed, changes, canUndo } = session
  const workflow = useMemo(() => session.workflow, [session, revision])
  const problem = useMemo(() => {
    try { session.validate() } catch (error) { return message(error) }
  }, [session, revision])
  const [selected, setSelected] = useState<string | undefined>(workflow.edges[0]?.key)
  const input = useRef<HTMLInputElement>(null)
  const readOnly = readOnlyReasons.length > 0
  const links = workflow.edges.reduce((sum, edge) => sum + edge.sources.length + edge.destinations.length, 0)
  const ids = (keys: readonly NodeKey[]) => keys.map(key => workflow.serviceByKey.get(key)!.id).join(', ')

  function edit(request: EditRequest) {
    try {
      session.edit({ ...request, revision })
      setSelected(request.edge)
      setNotice(undefined)
      refresh()
      return true
    } catch (error) {
      setNotice(`No change made. ${message(error)}.`)
      return false
    }
  }

  const undo = useCallback(() => {
    if (!session.undo()) return
    setNotice(undefined)
    refresh()
  }, [session, setNotice])

  useEffect(() => {
    function onKeyDown(event: KeyboardEvent) {
      if (!(event.ctrlKey || event.metaKey) || event.shiftKey || event.key.toLowerCase() !== 'z') return
      event.preventDefault()
      undo()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [undo])

  function download() {
    try {
      const bytes = session.exportBytes()
      const url = URL.createObjectURL(new Blob([bytes as Uint8Array<ArrayBuffer>], { type: 'application/yaml' }))
      const link = document.createElement('a')
      link.href = url
      link.download = changed ? name.replace(/(\.ya?ml)?$/i, '.edited.yaml') : name
      link.click()
      setTimeout(() => URL.revokeObjectURL(url), 1000)
    } catch (error) {
      setNotice(`Nothing was exported. ${message(error)}`)
    }
  }

  const mayDiscard = () => !changed || window.confirm(`Discard the unexported edits to ${name}?`)

  return (
    <div className="studio">
      <header>
        <svg className="mark" viewBox="0 0 24 24" aria-hidden="true">
          <path d="M2 5C7 5 6 12 10 12M2 19C7 19 6 12 10 12M18 12h4" /><path d="M14 7 19 12 14 17 9 12Z" />
        </svg>
        <h1>Ararat Studio</h1>
        <div className="file"><strong>{workflow.name ?? 'Untitled workflow'}</strong><span>{name}</span></div>
        <input ref={input} type="file" accept=".yaml,.yml" hidden aria-label="Workflow file" onChange={event => {
          const selected = event.target.files?.[0]
          event.target.value = ''
          if (selected && mayDiscard()) onImport(selected)
        }} />
        <button type="button" onClick={() => input.current!.click()}>Import YAML</button>
        <button type="button" onClick={() => { if (mayDiscard()) onReset() }}>Reset to reference</button>
        <button type="button" disabled={!canUndo} onClick={undo}>Undo</button>
        <button type="button" className="primary" disabled={!!problem} onClick={download}>
          {readOnly ? 'Download original' : 'Export YAML'}
        </button>
      </header>

      <main aria-label="Workflow canvas">
        <WorkflowCanvas workflow={workflow} selected={selected} readOnly={readOnly} onSelect={setSelected} onEdit={edit}
          onReject={reason => setNotice(`No change made. ${reason}.`)} />
        <div className="notice" role="alert">
          {notice && <p>{notice}<button type="button" onClick={() => setNotice(undefined)}>Dismiss</button></p>}
        </div>
      </main>

      <aside aria-label="Inspector">
        <div className="inspector-body">
          {readOnly && <div className="read-only"><strong>Read-only workflow</strong>
            <ul>{readOnlyReasons.map(reason => <li key={reason}>{reason}</li>)}</ul></div>}
          <Inspector workflow={workflow} selected={selected} readOnly={readOnly} onEdit={edit} />
        </div>
        <section className="changes" aria-live="polite">
          <h3>Changes to export</h3>
          {!changes.length && <p className="muted">None. Export returns the original file.</p>}
          <ul>{changes.map(({ edge, side, before, after, representationOnly }) => (
            <li key={edge + side}>
              <span>Hyperedge {workflow.edgeByKey.get(edge)!.id} {side}</span>
              {representationOnly ? 'ID spelling only' : <><del>{ids(before)}</del><ins>{ids(after)}</ins></>}
            </li>
          ))}</ul>
        </section>
      </aside>

      <footer>
        <span className={problem ? 'invalid' : readOnly ? 'neutral' : 'valid'}>
          {problem ? `Export blocked: ${problem}` : readOnly ? 'Read-only, original file available' : 'Local validation passed'}
        </span>
        <span>{workflow.services.length} services, {workflow.edges.length} hyperedges, {links} connections</span>
      </footer>
    </div>
  )
}
