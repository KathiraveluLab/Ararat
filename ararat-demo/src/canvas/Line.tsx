import { BaseEdge, getSmoothStepPath } from '@xyflow/react'
import type { EdgeProps } from '@xyflow/react'
import { BOX } from './layout'
import type { Point } from './layout'
import type { LineType } from './toFlow'

// Joins the points with curves that leave and arrive horizontally.
function curveThrough(points: Point[]): string {
  let path = `M ${points[0].x} ${points[0].y}`
  for (let i = 1; i < points.length; i++) {
    const from = points[i - 1]
    const to = points[i]
    const middle = (from.x + to.x) / 2
    path += ` C ${middle} ${from.y}, ${middle} ${to.y}, ${to.x} ${to.y}`
  }
  return path
}

export function Line(props: EdgeProps<LineType>) {
  const { sourceX, sourceY, targetX, targetY, data } = props
  const passes = data!.passes.flatMap(({ x, y }) => [
    { x: x - BOX.width / 2, y },
    { x: x + BOX.width / 2, y },
  ])
  const path = data!.isLoop
    ? getSmoothStepPath({ ...props, borderRadius: 14, offset: 26 })[0]
    : curveThrough([{ x: sourceX, y: sourceY }, ...passes, { x: targetX, y: targetY }])
  return <BaseEdge path={path} style={props.style} markerEnd={props.markerEnd} interactionWidth={16} />
}
