import type { Side } from '../document/compare'
import { hasCycle, type EdgeKey, type NodeKey, type Workflow } from './workflow'

type Target = { revision: number; edge: EdgeKey; side: Side; service: NodeKey }
export type Edit = Target & (
  | { kind: 'add' | 'remove' }
  | { kind: 'replace'; previous: NodeKey }
)

type WithoutRevision<T> = T extends unknown ? Omit<T, 'revision'> : never
export type EditRequest = WithoutRevision<Edit>

// Resolve a command against the current projection before touching the YAML document.
export function planEdit(workflow: Workflow, edit: EditRequest) {
  if (!['add', 'remove', 'replace'].includes(edit.kind)) throw new Error('Invalid edit kind')
  const edge = workflow.edgeByKey.get(edit.edge)
  if (!edge) throw new Error('Unknown hyperedge ' + edit.edge)
  if (!workflow.serviceByKey.has(edit.service)) throw new Error('Unknown service ' + edit.service)
  if (edit.side !== 'sources' && edit.side !== 'destinations') throw new Error('Invalid membership side')

  const name = 'service ' + workflow.serviceByKey.get(edit.service)!.id
  const members = edge[edit.side]
  const existing = edit.kind === 'replace' ? edit.previous : edit.service
  const index = members.indexOf(existing)
  if (edit.kind !== 'add' && index < 0) throw new Error('Missing member ' + existing)
  if (edit.kind === 'replace' && existing === edit.service) return
  if (edit.kind === 'remove') {
    if (members.length === 1) throw new Error('Cannot remove the last member of ' + edit.side + '. A hyperedge needs at least one')
  } else {
    if (members.includes(edit.service)) throw new Error(`Duplicate member: ${name} is already in ${edit.side}`)
    const opposite = edit.side === 'sources' ? edge.destinations : edge.sources
    if (opposite.includes(edit.service)) throw new Error(`Self-dependency: ${name} is already on the other side of this hyperedge`)
  }
  return {
    edgeIndex: workflow.edges.indexOf(edge),
    nodeIndex: workflow.services.indexOf(workflow.serviceByKey.get(edit.service)!),
    index: edit.kind === 'add' ? members.length : index,
    side: edit.side,
  }
}

// Explain an unavailable choice before the user commits it. DocumentSession.edit
// still performs the authoritative check on the resulting document.
export function editProblem(workflow: Workflow, edit: EditRequest): string | undefined {
  try {
    const plan = planEdit(workflow, edit)
    if (!plan || edit.kind === 'remove') return
    const edges = workflow.edges.map((edge, i) => {
      if (i !== plan.edgeIndex) return edge
      const members = [...edge[plan.side]]
      members.splice(plan.index, edit.kind === 'replace' ? 1 : 0, edit.service)
      return { ...edge, [plan.side]: members }
    })
    if (hasCycle({ ...workflow, edges })) return 'Cyclic workflow: this connection would create a loop'
  } catch (error) {
    return (error as Error).message
  }
}
