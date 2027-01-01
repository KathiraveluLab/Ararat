import { useEffect, useMemo, useState } from 'react'
import { Canvas } from './canvas/Canvas'
import { ExportDialog } from './ExportDialog'
import { samples } from './samples'
import { addStep, canUndo, currentText, undoStep } from './workflow/history'
import { readWorkflow } from './workflow/read'

const FIRST_FILE = 'multisource_fusion.yaml'
const HINT = 'Drag from a port to a dot to add a source, or from a dot to a port to add a destination.'

export function App() {
  const [file, setFile] = useState(() => ({
    name: FIRST_FILE,
    openedAt: 0,
    history: [samples.find((sample) => sample.name === FIRST_FILE)!.text],
  }))
  const [message, setMessage] = useState({ text: HINT, isError: false })
  const [exporting, setExporting] = useState(false)

  const text = currentText(file.history)
  const workflow = useMemo(() => readWorkflow(text), [text])

  function show(newText: string, isError = false) {
    setMessage({ text: newText, isError })
  }

  function openFile(name: string, newText: string) {
    try {
      readWorkflow(newText)
      const hasChanges = text !== file.history[0]
      if (hasChanges && !window.confirm(`Open ${name}? Your changes to ${file.name} will be lost. Export them first to keep them.`)) return
      setFile({ name, openedAt: Date.now(), history: [newText] })
      show(HINT)
    } catch (error) {
      show(`${name} was not opened. ${(error as Error).message}`, true)
    }
  }

  function applyEdit(edit: (text: string) => string, done: string) {
    try {
      setFile({ ...file, history: addStep(file.history, edit(text)) })
      show(done)
    } catch (error) {
      show((error as Error).message, true)
    }
  }

  function undo() {
    if (!canUndo(file.history)) return
    setFile({ ...file, history: undoStep(file.history) })
    show('Undid the last change.')
  }

  useEffect(() => {
    function onKeyDown(event: KeyboardEvent) {
      if ((event.ctrlKey || event.metaKey) && !event.shiftKey && event.key.toLowerCase() === 'z' && !exporting) {
        event.preventDefault()
        undo()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  })

  return (
    <>
      <header>
        <h1>{workflow.name || file.name}</h1>
        <select
          aria-label="Example workflow"
          value={samples.some((sample) => sample.name === file.name) ? file.name : ''}
          onChange={(event) => {
            const sample = samples.find(({ name }) => name === event.target.value)!
            openFile(sample.name, sample.text)
          }}
        >
          <option value="" disabled>
            Examples
          </option>
          {samples.map(({ name }) => (
            <option key={name}>{name}</option>
          ))}
        </select>
        <label className="button">
          Open file
          <input
            type="file"
            accept=".yaml,.yml"
            onChange={async (event) => {
              const chosen = event.target.files?.[0]
              if (chosen) openFile(chosen.name, await chosen.text())
              event.target.value = ''
            }}
          />
        </label>
        <button onClick={undo} disabled={!canUndo(file.history)}>
          Undo
        </button>
        <button className="primary" onClick={() => setExporting(true)}>
          Review and export
        </button>
      </header>
      <p className={message.isError ? 'message error' : 'message'} role="status">
        {message.text}
      </p>
      <Canvas key={file.openedAt} workflow={workflow} onEdit={applyEdit} onMessage={show} />
      <p className="help">
        <b>Remove</b> a line by pulling its end off the box. <b>Click a box</b> to mark it failed. Dashed lines do not wait for
        a confirmation.
        <br />
        <kbd>Tab</kbd> move <kbd>C</kbd> connect <kbd>Delete</kbd> remove a line <kbd>F</kbd> mark as failed{' '}
        <kbd>Ctrl Z</kbd> undo
      </p>
      {exporting && (
        <ExportDialog fileName={file.name} original={file.history[0]} text={text} onClose={() => setExporting(false)} />
      )}
    </>
  )
}
