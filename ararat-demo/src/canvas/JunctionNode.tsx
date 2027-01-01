import { Handle, Position } from '@xyflow/react'
import type { NodeProps } from '@xyflow/react'
import type { JunctionNodeType } from './toFlow'

export function JunctionNode({ data }: NodeProps<JunctionNodeType>) {
  const { edge, isLoop, color } = data
  return (
    <div className="junction" style={{ background: color }}>
      <Handle type="target" position={isLoop ? Position.Right : Position.Left} />
      <Handle type="source" position={isLoop ? Position.Left : Position.Right} />
      <span className="junction-label" style={{ color }}>
        {isLoop && '↺ '}
        {edge.label}
      </span>
    </div>
  )
}
