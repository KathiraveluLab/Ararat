import { useEffect, useRef } from 'react'
import { changedConnections, changedLines } from './workflow/diff'
import { readWorkflow } from './workflow/read'

interface Props {
  fileName: string
  original: string
  text: string
  onClose: () => void
}

function download(fileName: string, text: string) {
  const url = URL.createObjectURL(new Blob([text], { type: 'application/yaml' }))
  const link = document.createElement('a')
  link.href = url
  link.download = fileName
  link.click()
  URL.revokeObjectURL(url)
}

export function ExportDialog({ fileName, original, text, onClose }: Props) {
  const dialog = useRef<HTMLDialogElement>(null)
  useEffect(() => dialog.current!.showModal(), [])
  const changes = changedLines(original, text)
  const connections = changedConnections(readWorkflow(original), readWorkflow(text))

  return (
    <dialog ref={dialog} onClose={onClose}>
      <h2>Changes in {fileName}</h2>
      {changes.length === 0 && <p>Nothing changed. The export is the same as the opened file.</p>}
      {changes.length > 0 && connections.length === 0 && <p>The connections are the same. Only their order or the spacing changed.</p>}
      <ul className="connections">
        {connections.map((connection) => (
          <li key={connection}>{connection}</li>
        ))}
      </ul>
      <ol className="changes">
        {changes.map((change) => (
          <li key={change.kind + change.line} className={change.kind}>
            <span>{change.line}</span>
            <span>{change.kind === 'added' ? '+' : '−'}</span>
            <code>{change.text}</code>
          </li>
        ))}
      </ol>
      <footer>
        <button onClick={onClose}>Back</button>
        <button className="primary" onClick={() => download(fileName, text)}>
          Download YAML
        </button>
      </footer>
    </dialog>
  )
}
