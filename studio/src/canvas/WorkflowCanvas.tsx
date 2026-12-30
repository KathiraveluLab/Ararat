import {
  Background, BaseEdge, Controls, getBezierPath, Handle, Position, ReactFlow,
  type EdgeProps, type FinalConnectionState, type NodeChange, type NodeProps,
} from '@xyflow/react'
import '@xyflow/react/dist/style.css'
import { useMemo, useState } from 'react'
import { editProblem, type EditRequest } from '../domain/edits'
import type { Workflow } from '../domain/workflow'
import {
  connectionEdit, initialPositions, projectLinks, projectNodes,
  type CanvasNode, type JunctionNode, type LinkEdge, type Point, type ServiceNode,
} from './projection'

function ServiceCard({ data: { service }, selected, isConnectable }: NodeProps<ServiceNode>) {
  return (
    <div className={selected ? 'service selected' : 'service'}>
      <Handle type="target" position={Position.Left} className="port input" isConnectable={isConnectable} />
      <div className="service-text">
        <span className="service-id">{service.id}</span>
        <span className="service-name">{service.name}</span>
      </div>
      {service.joinMode === 'ANY' && <span className="badge" title="join_mode: ANY">ANY</span>}
      <Handle type="source" position={Position.Right} className="port output" isConnectable={isConnectable} />
    </div>
  )
}

function HyperedgeJunction({ data: { edge, color }, selected, isConnectable }: NodeProps<JunctionNode>) {
  return (
    <div className={selected ? 'junction selected' : 'junction'} style={{ color }}>
      <div className="diamond-row">
        <Handle type="target" position={Position.Left} className="port input" isConnectable={isConnectable} />
        <svg className="diamond" viewBox="-32 -32 64 64" aria-hidden="true">
          <path d="M0-29 29 0 0 29-29 0Z" />
          {selected && <path className="selection" d="M0-23 23 0 0 23-23 0Z" />}
        </svg>
        <span className="junction-id" title={edge.id}>{edge.id}</span>
        <Handle type="source" position={Position.Right} className="port output" isConnectable={isConnectable} />
      </div>
      <span className="junction-label" title={edge.label}>{edge.label}</span>
    </div>
  )
}

function MembershipLink({ data, targetY, markerEnd, style, interactionWidth, ...ends }: EdgeProps<LinkEdge>) {
  const { sourceX, sourceY, sourcePosition, targetX, targetPosition } = ends
  const [path] = getBezierPath({
    sourceX, sourceY, sourcePosition, targetX, targetPosition, targetY: targetY + (data?.offset ?? 0),
  })
  return <BaseEdge path={path} markerEnd={markerEnd} style={style} interactionWidth={interactionWidth} />
}

const fit = { maxZoom: 1.5, padding: 0.1 }
const nodeTypes = { service: ServiceCard, junction: HyperedgeJunction }
const edgeTypes = { membership: MembershipLink }

interface Props {
  workflow: Workflow
  selected?: string
  readOnly: boolean
  onSelect: (key?: string) => void
  onEdit: (edit: EditRequest) => void
  onReject: (reason: string) => void
}

export function WorkflowCanvas({ workflow, selected, readOnly, onSelect, onEdit, onReject }: Props) {
  // Coordinates and measured sizes are view state. Everything else is derived from the workflow.
  const [positions, setPositions] = useState<Record<string, Point>>(() => initialPositions(workflow))
  const [measured, setMeasured] = useState<Record<string, CanvasNode['measured']>>({})

  const nodes = useMemo(() => projectNodes(workflow).map((node): CanvasNode => ({
    ...node, position: positions[node.id], measured: measured[node.id], selected: node.id === selected,
  })), [workflow, positions, measured, selected])
  const links = useMemo(() => projectLinks(workflow, selected), [workflow, selected])

  function onNodesChange(changes: NodeChange<CanvasNode>[]) {
    for (const change of changes) {
      if (change.type === 'position' && change.position) {
        const { id, position } = change
        setPositions(current => ({ ...current, [id]: position }))
      } else if (change.type === 'dimensions' && change.dimensions) {
        const { id, dimensions } = change
        setMeasured(current => ({ ...current, [id]: dimensions }))
      } else if (change.type === 'select' && change.selected) {
        onSelect(change.id)
      }
    }
  }

  function problem(from: string, to: string) {
    try {
      return editProblem(workflow, connectionEdit(from, to))
    } catch (error) {
      return (error as Error).message
    }
  }

  function onConnectEnd(_: unknown, { isValid, fromHandle, toHandle }: FinalConnectionState) {
    if (isValid || !fromHandle || !toHandle) return
    if (fromHandle.nodeId === toHandle.nodeId && fromHandle.type === toHandle.type) return
    if (fromHandle.type === toHandle.type) {
      return onReject('Wrong direction: connect an output on the right to an input on the left')
    }
    const [from, to] = fromHandle.type === 'source' ? [fromHandle, toHandle] : [toHandle, fromHandle]
    onReject(problem(from.nodeId, to.nodeId) ?? 'These ports cannot be connected')
  }

  return (
    <ReactFlow<CanvasNode, LinkEdge>
      nodes={nodes} edges={links} nodeTypes={nodeTypes} edgeTypes={edgeTypes}
      onNodesChange={onNodesChange}
      onEdgeClick={(_, link) => onSelect(link.data!.hyperedge)}
      onPaneClick={() => onSelect()}
      nodesConnectable={!readOnly}
      isValidConnection={link => !problem(link.source, link.target)}
      onConnect={link => onEdit(connectionEdit(link.source, link.target))}
      onConnectEnd={onConnectEnd}
      connectionRadius={26} edgesFocusable={false}
      deleteKeyCode={null} selectionKeyCode={null} multiSelectionKeyCode={null}
      fitView fitViewOptions={fit} colorMode="dark" minZoom={0.25} maxZoom={2}
    >
      <Background gap={24} size={1.25} color="#353c47" />
      <Controls orientation="horizontal" showInteractive={false} fitViewOptions={fit} />
    </ReactFlow>
  )
}
