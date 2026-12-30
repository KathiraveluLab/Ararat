import { isScalar, isSeq, Scalar } from 'yaml'
import { planEdit, type Edit } from '../domain/edits'
import { memberships, type Workflow } from '../domain/workflow'
import { difference, expectedTree, requireMatch, type EndpointChange, type Fields } from './compare'
import { inspect, parse } from './yaml'

type Snapshot = ReturnType<typeof parse>
type HistoryEntry = { previous: Snapshot; change: EndpointChange }

export class DocumentSession {
  readonly #original: Uint8Array
  readonly #baseline: Snapshot
  readonly #history: HistoryEntry[] = []
  #current: Snapshot
  #revision = 0

  constructor(bytes: Uint8Array) {
    this.#original = new Uint8Array(bytes)
    this.#baseline = this.#current = parse(this.#original)
  }

  get revision() { return this.#revision }
  get canUndo() { return this.#history.length > 0 }
  get readOnlyReasons() { return [...this.#current.reasons] }
  get workflow(): Workflow { return structuredClone(this.#current.workflow) }
  get links() { return memberships(this.#current.workflow) }

  get changed() { return difference(this.#baseline.tree, this.#current.tree) !== undefined }

  get changes() {
    const result = []
    const initial = this.#baseline.tree.get('edges') as Fields[]
    const current = this.#current.tree.get('edges') as Fields[]
    for (const [i, edge] of this.#current.workflow.edges.entries()) {
      const before = this.#baseline.workflow.edges[i]
      for (const side of ['sources', 'destinations'] as const) {
        const original = initial[i].get(side)
        const updated = current[i].get(side)
        if (original && updated && difference(original, updated)) {
          result.push({
            edge: edge.key, side, before: [...before[side]], after: [...edge[side]],
            representationOnly: !difference([...before[side]], [...edge[side]]),
          })
        }
      }
    }
    return result
  }

  edit(command: Edit) {
    if (command.revision !== this.#revision) throw new Error('Stale document revision')
    if (this.#current.reasons.length) throw new Error('Read-only workflow')
    const plan = planEdit(this.#current.workflow, command)
    if (!plan) return false

    const { edgeIndex, nodeIndex, side, index } = plan
    const candidate = this.#current.document.clone()
    const list = candidate.getIn(['edges', edgeIndex, side], true)
    const id = candidate.getIn(['nodes', nodeIndex, 'id'], true)
    if (!isSeq(list) || !isScalar(id)) throw new Error('Invalid endpoint path')

    const row = (this.#current.tree.get('edges') as Fields[])[edgeIndex]
    const values = [...(row.get(side) as EndpointChange['values'])]
    if (command.kind === 'remove') {
      list.delete(index)
      values.splice(index, 1)
    } else {
      // Copy the spelling and style, without copying the declaration's comments or range.
      const reference = new Scalar(id.value)
      reference.type = id.type
      const count = command.kind === 'replace' ? 1 : 0
      list.items.splice(index, count, reference)
      values.splice(index, count, id.value as string | bigint)
    }
    const change = { edgeIndex, side, values }
    const next = inspect(candidate)
    if (next.reasons.length) throw new Error(next.reasons.join(', '))
    requireMatch(expectedTree(this.#current.tree, [change]), next.tree)
    this.#history.push({ previous: this.#current, change })
    this.#current = next
    this.#revision++
    return true
  }

  undo() {
    const entry = this.#history.pop()
    if (!entry) return false
    this.#current = entry.previous
    this.#revision++
    return true
  }

  validate() {
    const bytes = this.exportBytes()
    return { revision: this.#revision, size: bytes.length, scope: 'local' } as const
  }

  exportBytes(): Uint8Array {
    const expected = expectedTree(this.#baseline.tree, this.#history.map(entry => entry.change))
    requireMatch(expected, this.#current.tree)
    if (!this.changed) return this.#original.slice()

    // Match the compact flow style of Ararat's workflows so an edit stays a small diff.
    const bytes = new TextEncoder().encode(this.#current.document.toString({ lineWidth: 0, flowCollectionPadding: false }))
    const exported = parse(bytes)
    if (exported.reasons.length) throw new Error(exported.reasons.join(', '))
    requireMatch(expected, exported.tree)
    return bytes
  }
}
