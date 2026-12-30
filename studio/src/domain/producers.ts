import type { NodeKey, Workflow } from './workflow'

export function configuredInput(workflow: Workflow, destination: NodeKey) {
  const target = workflow.serviceByKey.get(destination)
  if (!target) throw new Error('Unknown destination ' + destination)
  const producers = new Set<NodeKey>()
  if (target.jsonIO) {
    for (const edge of workflow.edges) {
      if (!edge.destinations.includes(destination)) continue
      for (const source of edge.sources) {
        if (workflow.serviceByKey.get(source)!.jsonIO) producers.add(source)
      }
    }
  }

  const ids = [...producers].sort((a, b) => {
    const left = BigInt(workflow.serviceByKey.get(a)!.id)
    const right = BigInt(workflow.serviceByKey.get(b)!.id)
    return left < right ? -1 : left > right ? 1 : 0
  })
  const shape = ids.length === 0 ? 'fallback' : ids.length === 1 ? 'raw' : 'id-keyed'
  return {
    producers: ids,
    shape: target.jsonIO ? shape : 'disabled',
    fallback: target.jsonInput == null ? 'no-input' : 'starting-input',
    delivery: 'unknown',
  } as const
}
