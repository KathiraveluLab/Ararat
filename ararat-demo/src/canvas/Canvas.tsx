import { useEffect, useMemo, useState } from 'react'
import type { KeyboardEvent } from 'react'
import { Background, Controls, ReactFlow } from '@xyflow/react'
import type { ReactFlowInstance } from '@xyflow/react'
import { addEndpoint, removeEndpoint } from '../workflow/edit'
import { findBlocked } from '../workflow/failures'
import { findLoopEdges } from '../workflow/loops'
import type { Workflow } from '../workflow/types'
import { JunctionNode } from './JunctionNode'
import { layoutWorkflow } from './layout'
import { Line } from './Line'
import { ServiceNode } from './ServiceNode'
import { junctionKey, toLines, toNodes } from './toFlow'
import type { JunctionNodeType, LineType, ServiceNodeType } from './toFlow'

const nodeTypes = { service: ServiceNode, junction: JunctionNode }
const edgeTypes = { line: Line }

type CanvasNode = ServiceNodeType | JunctionNodeType

interface Props {
  workflow: Workflow
  onEdit: (edit: (text: string) => string, done: string) => void
  onMessage: (text: string, isError?: boolean) => void
}

export function Canvas({ workflow, onEdit, onMessage }: Props) {
  const [failed, setFailed] = useState<Set<string>>(new Set())
  const [picked, setPicked] = useState<string>() // the item chosen with the C key
  const [flow, setFlow] = useState<ReactFlowInstance<CanvasNode, LineType>>()

  const loopEdges = useMemo(() => findLoopEdges(workflow.hyperedges), [workflow])
  const layout = useMemo(() => layoutWorkflow(workflow, loopEdges), [workflow, loopEdges])
  const blocked = useMemo(() => findBlocked(workflow, failed, loopEdges), [workflow, failed, loopEdges])
  const nodes = useMemo(() => toNodes(workflow, layout, loopEdges, failed, blocked), [workflow, layout, loopEdges, failed, blocked])
  const lines = useMemo(
    () => toLines(workflow, layout, loopEdges, new Set([...failed, ...blocked])),
    [workflow, layout, loopEdges, failed, blocked],
  )

  useEffect(() => {
    flow?.fitView({ padding: '6%', maxZoom: 1.2 })
  }, [flow, layout])

  function connect(fromId: string, toId: string) {
    const from = nodes.find((node) => node.id === fromId)!
    const to = nodes.find((node) => node.id === toId)!
    if (from.type === 'service' && to.type === 'junction') {
      const { service } = from.data
      const { edge } = to.data
      onEdit((text) => addEndpoint(text, edge.id, 'source', service.id), `Node ${service.id} is now a source of ${edge.label}.`)
    } else if (from.type === 'junction' && to.type === 'service') {
      const { edge } = from.data
      const { service } = to.data
      onEdit((text) => addEndpoint(text, edge.id, 'destination', service.id), `Node ${service.id} is now a destination of ${edge.label}.`)
    } else {
      onMessage('A line must join a node and a junction dot.', true)
    }
  }

  function removeLine(line: LineType) {
    const { edgeId, side, nodeId } = line.data!
    onEdit((text) => removeEndpoint(text, edgeId, side, nodeId), `Node ${nodeId} is no longer a ${side} of this hyperedge.`)
  }

  function toggleFailed(id: string) {
    const next = new Set(failed)
    if (!next.delete(id)) next.add(id)
    setFailed(next)
  }

  function onKeyDown(event: KeyboardEvent) {
    if (event.ctrlKey || event.metaKey) return
    const item = (event.target as Element).closest('.react-flow__node, .react-flow__edge')
    const node = nodes.find(({ id }) => id === item?.getAttribute('data-id'))
    const line = lines.find(({ id }) => id === item?.getAttribute('data-id'))
    const key = event.key.toLowerCase()

    if (key === 'escape') setPicked(undefined)
    if (key === 'f' && node?.type === 'service') toggleFailed(node.data.service.id)
    if (key === 'c' && node) {
      if (picked) connect(picked, node.id)
      else onMessage(`Start: ${node.ariaLabel}. Move with Tab and press C again to connect, or Escape to stop.`)
      setPicked(picked ? undefined : node.id)
    }
    if ((key === 'delete' || key === 'backspace') && line) {
      removeLine(line)
      // The line may be gone now, so move the keyboard focus to its junction.
      document.querySelector<HTMLElement>(`[data-id="${junctionKey(line.data!.edgeId)}"]`)?.focus()
    }
  }

  const list = (ids: Set<string>) => [...ids].join(', ') || 'none'
  return (
    <div className="canvas" onKeyDown={onKeyDown}>
      <ReactFlow<CanvasNode, LineType>
        nodes={nodes.map((node) => ({ ...node, className: node.id === picked ? 'picked' : '' }))}
        edges={lines}
        nodeTypes={nodeTypes}
        edgeTypes={edgeTypes}
        onInit={setFlow}
        onConnect={({ source, target }) => connect(source, target)}
        onReconnect={() => onMessage('Drop the line on empty space to remove it. To add a line, drag from a port.', true)}
        onReconnectEnd={(_event, line, _end, state) => {
          if (!state.toHandle) removeLine(line)
        }}
        onNodeClick={(_event, node) => node.type === 'service' && toggleFailed(node.data.service.id)}
        nodesDraggable={false}
        connectOnClick={false}
        deleteKeyCode={null}
        connectionRadius={35}
        minZoom={0.2}
      >
        <Background color="#d2d2d7" gap={24} />
        <Controls showInteractive={false} />
      </ReactFlow>
      <p className="failures">
        Failure preview: failed {list(failed)}, blocked {list(blocked)}{' '}
        {failed.size > 0 && <button onClick={() => setFailed(new Set())}>Clear</button>}
      </p>
    </div>
  )
}
