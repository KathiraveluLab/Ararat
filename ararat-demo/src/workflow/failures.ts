import type { Workflow } from './types'

// The nodes that cannot run when the given nodes fail (see docs/USER-GUIDE.md in Ararat):
// an ALL node is blocked once one incoming hyperedge is dead, an ANY node only when all are.
// A hyperedge is dead when one of its sources failed or is blocked. Loop edges never block.
export function findBlocked(workflow: Workflow, failed: Set<string>, loopEdges: Set<string>): Set<string> {
  const forward = workflow.hyperedges.filter((edge) => !loopEdges.has(edge.id))
  const blocked = new Set<string>()
  const isStopped = (id: string) => failed.has(id) || blocked.has(id)

  let changed = true
  while (changed) {
    changed = false
    for (const { id, joinMode } of workflow.services) {
      if (isStopped(id)) continue
      const incoming = forward.filter((edge) => edge.destinations.includes(id))
      const dead = incoming.filter((edge) => edge.sources.some(isStopped))
      if (dead.length > 0 && (joinMode === 'ALL' || dead.length === incoming.length)) {
        blocked.add(id)
        changed = true
      }
    }
  }
  return blocked
}
