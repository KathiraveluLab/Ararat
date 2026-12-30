import { MarkerType, type Edge, type Node } from '@xyflow/react'
import type { EditRequest } from '../domain/edits'
import { memberships, type EdgeKey, type Hyperedge, type NodeKey, type Service, type Workflow } from '../domain/workflow'

export type ServiceNode = Node<{ service: Service }, 'service'>
export type JunctionNode = Node<{ edge: Hyperedge; color: string }, 'junction'>
export type CanvasNode = ServiceNode | JunctionNode
export type LinkEdge = Edge<{ hyperedge: EdgeKey; offset: number }, 'membership'>
export type Point = { x: number; y: number }

const sizes = { service: { width: 208, height: 64 }, junction: { width: 176, height: 104 } }
const columnGap = 300
const rowGap = 120
// Teal and violet identify the reference cohorts. Further hyperedges use the last two, then repeat.
const colors = ['#5eead4', '#a78bfa', '#fbbf24', '#f472b6']

export const isEdgeKey = (key: string): key is EdgeKey => key.startsWith('edge:')
const isNodeKey = (key: string): key is NodeKey => key.startsWith('node:')

export function cohortColor(workflow: Workflow, key: EdgeKey): string {
  return colors[workflow.edges.findIndex(edge => edge.key === key) % colors.length]
}

// Put each vertex one column after its furthest predecessor. If a read-only
// workflow has a cycle, place the first remaining vertex to break it.
function columns(workflow: Workflow): string[][] {
  const incoming = new Map<string, string[]>()
  for (const vertex of [...workflow.services, ...workflow.edges]) incoming.set(vertex.key, [])
  for (const link of memberships(workflow)) incoming.get(link.to)!.push(link.from)

  const depth = new Map<string, number>()
  const result: string[][] = []
  const pending = new Set(incoming.keys())
  while (pending.size) {
    const keys = [...pending]
    const key = keys.find(k => incoming.get(k)!.every(from => !pending.has(from))) ?? keys[0]
    const column = Math.max(0, ...incoming.get(key)!.map(from => (depth.get(from) ?? -1) + 1))
    pending.delete(key)
    depth.set(key, column)
    ;(result[column] ??= []).push(key)
  }
  return result
}

// Initial positions only. They belong to the view and never reach the YAML document.
export function initialPositions(workflow: Workflow): Record<string, Point> {
  const centers = new Map<string, number>()
  const positions: Record<string, Point> = {}
  for (const [column, keys] of columns(workflow).entries()) {
    let previous = -Infinity
    for (const [row, key] of (keys ?? []).entries()) {
      const edge = isEdgeKey(key) ? workflow.edgeByKey.get(key) : undefined
      let center = (row - (keys.length - 1) / 2) * rowGap
      if (edge) {
        const sources = edge.sources.map(source => centers.get(source) ?? 0)
        center = Math.max(previous + rowGap, sources.reduce((sum, y) => sum + y, 0) / sources.length)
      }
      previous = center
      centers.set(key, center)
      const { width, height } = edge ? sizes.junction : sizes.service
      positions[key] = { x: column * columnGap - width / 2, y: center - height / 2 }
    }
  }
  return positions
}

// Junctions exist only here. The workflow keeps them as hyperedges.
export function projectNodes(workflow: Workflow): CanvasNode[] {
  const position = { x: 0, y: 0 }
  return [
    ...workflow.services.map((service): ServiceNode => ({
      id: service.key, type: 'service', position, ...sizes.service, data: { service },
      ariaLabel: `Service ${service.id}, ${service.name}${service.joinMode === 'ANY' ? ', join mode ANY' : ''}`,
    })),
    ...workflow.edges.map((edge): JunctionNode => ({
      id: edge.key, type: 'junction', position, ...sizes.junction, data: { edge, color: cohortColor(workflow, edge.key) },
      ariaLabel: `Hyperedge ${edge.id}, ${edge.label}, ${edge.sources.length} sources, ${edge.destinations.length} destinations`,
    })),
  ]
}

export function projectLinks(workflow: Workflow, selected?: string): LinkEdge[] {
  const arrivals = new Map<NodeKey, EdgeKey[]>()
  for (const edge of workflow.edges) {
    for (const service of edge.destinations) arrivals.set(service, [...arrivals.get(service) ?? [], edge.key])
  }
  return memberships(workflow).map(link => {
    const edge = workflow.edgeByKey.get(link.edge)!
    const service = workflow.serviceByKey.get(link.service)!
    const color = cohortColor(workflow, link.edge)
    const active = selected === link.edge
    // Spread arrowheads along the input port so each incoming hyperedge stays visible.
    const slots = link.side === 'destinations' ? arrivals.get(link.service)! : [link.edge]
    const spacing = Math.min(16, 32 / slots.length)
    return {
      id: link.key, type: 'membership', source: link.from, target: link.to,
      data: { hyperedge: link.edge, offset: (slots.indexOf(link.edge) - (slots.length - 1) / 2) * spacing },
      className: active ? 'active' : undefined,
      style: { stroke: color, strokeWidth: active ? 3 : 2, strokeDasharray: edge.blocking ? undefined : '6 4' },
      markerEnd: { type: MarkerType.ArrowClosed, color, width: 30, height: 30, markerUnits: 'userSpaceOnUse' },
      ariaLabel: `${service.name} is a ${link.side === 'sources' ? 'source' : 'destination'} of hyperedge ${edge.id}`,
    }
  })
}

// A canvas connection names a membership, never a direct service-to-service link.
export function connectionEdit(from: string, to: string): EditRequest {
  if (isNodeKey(from) && isEdgeKey(to)) return { kind: 'add', edge: to, side: 'sources', service: from }
  if (isEdgeKey(from) && isNodeKey(to)) return { kind: 'add', edge: from, side: 'destinations', service: to }
  throw new Error(isNodeKey(from)
    ? 'Services connect through a hyperedge junction, not directly to each other'
    : 'A junction connects only to services')
}
