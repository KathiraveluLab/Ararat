import type { Fields, Side, Value } from '../document/compare'

export type NodeKey = `node:${string}`
export type EdgeKey = `edge:${string}`

export interface Service {
  key: NodeKey
  id: string
  name: string
  joinMode: 'ALL' | 'ANY'
  platform: string
  image: string
  retryOnWorkerLoss: boolean
  jsonIO: boolean
  jsonInput: Fields | null | undefined
  jsonFields: Fields | null | undefined
}

export interface Hyperedge {
  key: EdgeKey
  id: string
  label: string
  sources: readonly NodeKey[]
  destinations: readonly NodeKey[]
  blocking: boolean
  feedback: boolean | null | undefined
}

export interface Workflow {
  name?: string
  policy: string
  services: readonly Service[]
  edges: readonly Hyperedge[]
  serviceByKey: ReadonlyMap<NodeKey, Service>
  edgeByKey: ReadonlyMap<EdgeKey, Hyperedge>
}

export interface Membership {
  key: string
  edge: EdgeKey
  side: Side
  service: NodeKey
  from: NodeKey | EdgeKey
  to: NodeKey | EdgeKey
}

export function memberships(workflow: Workflow): Membership[] {
  const links: Membership[] = []
  for (const edge of workflow.edges) {
    for (const side of ['sources', 'destinations'] as const) {
      for (const service of edge[side]) {
        const source = side === 'sources'
        links.push({
          key: `${edge.key}/${source ? 'source' : 'destination'}/${service}`,
          edge: edge.key, side, service,
          from: source ? service : edge.key,
          to: source ? edge.key : service,
        })
      }
    }
  }
  return links
}

// A topological walk over the incidence graph avoids expanding every source–destination pair.
export function hasCycle(workflow: Workflow): boolean {
  const outgoing = new Map<string, string[]>()
  const incoming = new Map<string, number>()
  for (const vertex of [...workflow.services, ...workflow.edges]) {
    outgoing.set(vertex.key, [])
    incoming.set(vertex.key, 0)
  }
  for (const link of memberships(workflow)) {
    outgoing.get(link.from)!.push(link.to)
    incoming.set(link.to, incoming.get(link.to)! + 1)
  }
  const ready = [...incoming.keys()].filter(key => incoming.get(key) === 0)
  for (let i = 0; i < ready.length; i++) {
    for (const key of outgoing.get(ready[i])!) {
      const count = incoming.get(key)! - 1
      incoming.set(key, count)
      if (count === 0) ready.push(key)
    }
  }
  return ready.length !== incoming.size
}

export function normalizeId(value: Value | undefined, path: string): string {
  if (typeof value !== 'bigint' && !(typeof value === 'string' && /^[+-]?[0-9]+$/.test(value))) {
    throw new Error(`${path} must be a decimal integer ID`)
  }
  const id = BigInt(value)
  if (id < -(2n ** 63n) || id >= 2n ** 63n) {
    throw new Error(`${path} exceeds the signed 64-bit range`)
  }
  return id.toString()
}
