import { MarkerType, Position } from '@xyflow/react'
import type { Edge, Node, NodeHandle } from '@xyflow/react'
import type { Hyperedge, Service, Side, Workflow } from '../workflow/types'
import { BOX, DOT, lineId } from './layout'
import type { Layout, Point } from './layout'

export type ServiceState = 'ok' | 'failed' | 'blocked'

// Every hyperedge gets its own port on a node, so two lines never share an end.
export type ServiceNodeType = Node<{ service: Service; state: ServiceState; inputs: string[]; outputs: string[] }, 'service'>
export type JunctionNodeType = Node<{ edge: Hyperedge; isLoop: boolean; color: string }, 'junction'>
export type LineType = Edge<{ edgeId: string; side: Side; nodeId: string; isLoop: boolean; passes: Point[] }, 'line'>

const COLORS = ['#0066cc', '#c2410c', '#7d3ac1', '#1d7a3a', '#c2185b', '#7a5c00']
const PORT = 12

export const serviceKey = (id: string) => `node-${id}`
export const junctionKey = (id: string) => `junction-${id}`
export const portY = (index: number, count: number) => (BOX.height * (index + 1)) / (count + 1)

// Tells React Flow where the ports are, so lines are right before the page has been measured.
function servicePorts(inputs: string[], outputs: string[]): NodeHandle[] {
  const ports = (ids: string[], type: 'source' | 'target') =>
    ids.map((id, index) => ({
      id,
      type,
      position: type === 'target' ? Position.Left : Position.Right,
      x: (type === 'target' ? 0 : BOX.width) - PORT / 2,
      y: portY(index, ids.length) - PORT / 2,
      width: PORT,
      height: PORT,
    }))
  return [...ports(inputs, 'target'), ...ports(outputs, 'source')]
}

// Both ports cover the whole dot, so a line can start or be dropped anywhere on it.
// A loop runs from right to left, so its junction is turned around.
function junctionPorts(isLoop: boolean): NodeHandle[] {
  const left = { position: Position.Left, x: 0, y: 0, width: DOT, height: DOT }
  const right = { ...left, position: Position.Right }
  return [
    { type: 'target', ...(isLoop ? right : left) },
    { type: 'source', ...(isLoop ? left : right) },
  ]
}

function size(centre: Point, width: number, height: number) {
  return { position: { x: centre.x - width / 2, y: centre.y - height / 2 }, width, height, measured: { width, height } }
}

export function toNodes(workflow: Workflow, layout: Layout, loopEdges: Set<string>, failed: Set<string>, blocked: Set<string>) {
  const portsOf = (edges: Hyperedge[]) =>
    edges.length === 0
      ? ['new']
      : edges.map((edge) => edge.id).sort((a, b) => layout.dots.get(a)!.y - layout.dots.get(b)!.y)

  const services = workflow.services.map((service): ServiceNodeType => {
    const { id, name, joinMode } = service
    const inputs = portsOf(workflow.hyperedges.filter((edge) => edge.destinations.includes(id)))
    const outputs = portsOf(workflow.hyperedges.filter((edge) => edge.sources.includes(id)))
    const state = failed.has(id) ? 'failed' : blocked.has(id) ? 'blocked' : 'ok'
    return {
      id: serviceKey(id),
      type: 'service',
      ...size(layout.boxes.get(id)!, BOX.width, BOX.height),
      handles: servicePorts(inputs, outputs),
      data: { service, state, inputs, outputs },
      ariaLabel: `Node ${id}, ${name}, join mode ${joinMode}${state === 'ok' ? '' : `, ${state}`}`,
    }
  })
  const junctions = workflow.hyperedges.map((edge, index): JunctionNodeType => ({
    id: junctionKey(edge.id),
    type: 'junction',
    ...size(layout.dots.get(edge.id)!, DOT, DOT),
    handles: junctionPorts(loopEdges.has(edge.id)),
    data: { edge, isLoop: loopEdges.has(edge.id), color: COLORS[index % COLORS.length] },
    ariaLabel: `Junction ${edge.label}, from nodes ${edge.sources.join(', ')} to nodes ${edge.destinations.join(', ')}`,
  }))
  return [...services, ...junctions]
}

export function toLines(workflow: Workflow, layout: Layout, loopEdges: Set<string>, stopped: Set<string>): LineType[] {
  return workflow.hyperedges.flatMap((edge, index) => {
    const color = COLORS[index % COLORS.length]
    const isLoop = loopEdges.has(edge.id)
    const isDead = !isLoop && edge.sources.some((id) => stopped.has(id))
    const line = (side: Side, nodeId: string): LineType => {
      const id = lineId(edge.id, side, nodeId)
      const ends =
        side === 'source'
          ? { source: serviceKey(nodeId), sourceHandle: edge.id, target: junctionKey(edge.id) }
          : { source: junctionKey(edge.id), target: serviceKey(nodeId), targetHandle: edge.id }
      return {
        id,
        type: 'line',
        ...ends,
        data: { edgeId: edge.id, side, nodeId, isLoop, passes: layout.passes.get(id) ?? [] },
        reconnectable: side === 'source' ? 'source' : 'target', // only the end at the node can be pulled off
        className: isDead ? 'dead' : '',
        style: { stroke: color, strokeDasharray: edge.blocking ? undefined : '7 6' },
        markerEnd: side === 'destination' ? { type: MarkerType.ArrowClosed, color, width: 18, height: 18 } : undefined,
        ariaLabel: side === 'source' ? `Line from node ${nodeId} to ${edge.label}` : `Line from ${edge.label} to node ${nodeId}`,
      }
    }
    return [
      ...edge.sources.map((id) => line('source', id)),
      ...edge.destinations.map((id) => line('destination', id)),
    ]
  })
}
