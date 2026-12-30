import { useId, useRef, useState } from 'react'
import { cohortColor } from './canvas/projection'
import type { Side } from './document/compare'
import { editProblem, type EditRequest } from './domain/edits'
import { configuredInput } from './domain/producers'
import type { EdgeKey, Hyperedge, NodeKey, Service, Workflow } from './domain/workflow'

interface Props {
  workflow: Workflow
  selected?: string
  readOnly: boolean
  onEdit: (edit: EditRequest) => boolean
}

export function Inspector({ workflow, selected, readOnly, onEdit }: Props) {
  const edge = workflow.edgeByKey.get(selected as EdgeKey)
  const service = workflow.serviceByKey.get(selected as NodeKey)
  if (edge) return (
    <>
      <div className="heading" style={{ color: cohortColor(workflow, edge.key) }}>
        <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 1 15 8 8 15 1 8Z" /></svg>
        <h2>Hyperedge {edge.id}</h2>
        <p className="edge-label">{edge.label}</p>
      </div>
      <p className="muted">{edge.blocking ? 'Blocking' : 'Non-blocking'}. Activates after every source completes.</p>
      {(['sources', 'destinations'] as const).map(side => (
        <Members key={edge.key + side} {...{ workflow, edge, side, readOnly, onEdit }} />
      ))}
    </>
  )
  if (service) return <ServiceDetails workflow={workflow} service={service} />
  return (
    <>
      <h2>Nothing selected</h2>
      <p className="muted">Select a diamond to edit the sources and destinations of its hyperedge.</p>
    </>
  )
}

function Members({ workflow, edge, side, readOnly, onEdit }: {
  workflow: Workflow; edge: Hyperedge; side: Side; readOnly: boolean; onEdit: Props['onEdit']
}) {
  const [choice, setChoice] = useState<NodeKey | ''>('')
  const [pending, setPending] = useState<NodeKey>()
  const chooser = useRef<HTMLSelectElement>(null)
  const id = useId()
  const members = edge[side]
  const previous = pending && members.includes(pending) ? pending : undefined
  const noun = side === 'sources' ? 'source' : 'destination'
  const title = side === 'sources' ? 'Sources' : 'Destinations'

  const request = (service: NodeKey): EditRequest => previous
    ? { kind: 'replace', edge: edge.key, side, service, previous }
    : { kind: 'add', edge: edge.key, side, service }

  function commit(edit: EditRequest) {
    if (!onEdit(edit)) return
    setChoice('')
    setPending(undefined)
    // The pressed control may disappear, so keep keyboard focus in this group.
    chooser.current?.focus()
  }

  return (
    <section aria-labelledby={id}>
      <div className="section-title"><h3 id={id}>{title}</h3><span>{members.length}</span></div>
      <ul className="members">
        {members.map(key => {
          const service = workflow.serviceByKey.get(key)!
          return (
            <li key={key} className={key === previous ? 'pending' : undefined}>
              <span className="service-id">{service.id}</span>
              <span className="member-name">{service.name}</span>
              {!readOnly && <span className="row-actions">
                <button type="button" aria-label={`Replace ${noun} ${service.id}`} onClick={() => {
                  setPending(key)
                  setChoice('')
                  chooser.current?.focus()
                }}>Replace</button>
                <button type="button" aria-label={`Remove ${noun} ${service.id}`} disabled={members.length === 1}
                  onClick={() => commit({ kind: 'remove', edge: edge.key, side, service: key })}>Remove</button>
              </span>}
            </li>
          )
        })}
      </ul>
      {!readOnly && members.length === 1 && <p className="muted">A hyperedge needs at least one {noun}.</p>}
      {!readOnly && (
        <form className="chooser" onSubmit={event => {
          event.preventDefault()
          if (choice) commit(request(choice))
        }} onKeyDown={event => { if (event.key === 'Escape') setPending(undefined) }}>
          <label htmlFor={id + 'choice'}>
            {previous ? `Replace ${noun} ${workflow.serviceByKey.get(previous)!.id} with` : `Add a ${noun}`}
          </label>
          <select id={id + 'choice'} ref={chooser} value={choice} onChange={event => setChoice(event.target.value as NodeKey)}>
            <option value="">Choose a service</option>
            {workflow.services.map(service => {
              const reason = service.key === previous ? 'Current member' : editProblem(workflow, request(service.key))
              return (
                <option key={service.key} value={service.key} disabled={!!reason}>
                  {service.id} {service.name}{reason && ` (${reason.split(':')[0].toLowerCase()})`}
                </option>
              )
            })}
          </select>
          <button type="submit" disabled={!choice}>{previous ? `Replace ${noun}` : `Add ${noun}`}</button>
          {previous && <button type="button" onClick={() => setPending(undefined)}>Cancel</button>}
        </form>
      )}
    </section>
  )
}

function ServiceDetails({ workflow, service }: { workflow: Workflow; service: Service }) {
  const input = configuredInput(workflow, service.key)
  const producers = input.producers.map(key => workflow.serviceByKey.get(key)!.id).join(', ')
  const incoming = workflow.edges.filter(edge => edge.destinations.includes(service.key)).map(edge => edge.id)
  const rows = [
    ['Join mode', service.joinMode],
    ['Incoming hyperedges', incoming.join(', ') || 'None'],
    ['Platform', service.platform || 'Not set'],
    ['Image', service.image || 'Not set'],
    ['JSON exchange', service.jsonIO ? 'Enabled' : 'Disabled'],
    ['Configured producers', producers || 'None'],
  ]
  return (
    <>
      <h2>Service {service.id}</h2>
      <p className="service-title">{service.name}</p>
      <dl>{rows.map(([term, value]) => <div key={term}><dt>{term}</dt><dd>{value}</dd></div>)}</dl>
      {service.joinMode === 'ANY' && <p className="muted">ANY: one complete incoming hyperedge is enough to start this service.</p>}
      <p className="muted">Service settings are read-only here and are exported unchanged.</p>
    </>
  )
}
