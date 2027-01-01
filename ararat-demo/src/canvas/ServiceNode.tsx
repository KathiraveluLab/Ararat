import { Handle, Position } from '@xyflow/react'
import type { NodeProps } from '@xyflow/react'
import { portY } from './toFlow'
import type { ServiceNodeType } from './toFlow'

export function ServiceNode({ data }: NodeProps<ServiceNodeType>) {
  const { service, state, inputs, outputs } = data
  return (
    <div className={`service ${state}`}>
      {inputs.map((id, index) => (
        <Handle key={id} id={id} type="target" position={Position.Left} style={{ top: portY(index, inputs.length) }} />
      ))}
      <span className="service-id">{service.id}</span>
      <span className="service-text">
        <strong>{service.name}</strong>
        <small>{state === 'ok' ? service.platform || 'no platform' : state}</small>
      </span>
      {service.joinMode === 'ANY' && <span className="badge">ANY</span>}
      {outputs.map((id, index) => (
        <Handle key={id} id={id} type="source" position={Position.Right} style={{ top: portY(index, outputs.length) }} />
      ))}
    </div>
  )
}
