import type { Hyperedge, Side, Workflow } from '../workflow/types'

export interface Point {
  x: number
  y: number
}

export interface Layout {
  boxes: Map<string, Point> // centre of each node
  dots: Map<string, Point> // centre of each junction
  passes: Map<string, Point[]> // where a long line crosses the columns between its ends
}

export const BOX = { width: 200, height: 76 }
export const DOT = 24
const GAP_X = 200
const GAP_Y = 34
const PASS_HEIGHT = 20
const DOT_SPACING = 58

const average = (numbers: number[]) => numbers.reduce((sum, n) => sum + n, 0) / numbers.length
const columnX = (column: number) => column * (BOX.width + GAP_X)

export function lineId(edgeId: string, side: Side, nodeId: string) {
  return `${edgeId}:${side}:${nodeId}`
}

// A node stands one column to the right of the furthest node that leads to it.
function findColumns(workflow: Workflow, forward: Hyperedge[]): Map<string, number> {
  const columns = new Map<string, number>()
  function columnOf(id: string): number {
    if (!columns.has(id)) {
      const before = forward.filter((edge) => edge.destinations.includes(id)).flatMap((edge) => edge.sources)
      columns.set(id, Math.max(-1, ...before.map(columnOf)) + 1)
    }
    return columns.get(id)!
  }
  workflow.services.forEach((service) => columnOf(service.id))
  return columns
}

// One place in a column: a node, or free space that a long line passes through.
interface Slot {
  key: string
  column: number
  height: number
}

function findSlots(workflow: Workflow, forward: Hyperedge[], columns: Map<string, number>): Slot[] {
  const slots: Slot[] = workflow.services.map(({ id }) => ({
    key: id,
    column: columns.get(id)!,
    height: BOX.height,
  }))
  for (const edge of forward) {
    const last = lastSourceColumn(edge, columns)
    const addPasses = (line: string, from: number, to: number) => {
      for (let column = from; column < to; column++) {
        slots.push({ key: `${line}@${column}`, column, height: PASS_HEIGHT })
      }
    }
    for (const id of edge.sources) {
      addPasses(lineId(edge.id, 'source', id), columns.get(id)! + 1, last + 1)
    }
    for (const id of edge.destinations) {
      addPasses(lineId(edge.id, 'destination', id), last + 1, columns.get(id)!)
    }
  }
  return slots
}

function lastSourceColumn(edge: Hyperedge, columns: Map<string, number>) {
  return Math.max(...edge.sources.map((id) => columns.get(id)!))
}

// Stacks the places of each column from top to bottom, so nothing in a column can overlap.
// Nodes keep the order of the file, so they do not swap places after an edit.
function stackColumns(slots: Slot[]): Map<string, number> {
  const y = new Map<string, number>()
  const lastColumn = Math.max(0, ...slots.map((slot) => slot.column))
  for (let column = 0; column <= lastColumn; column++) {
    const stack = slots.filter((slot) => slot.column === column)
    const height = stack.reduce((sum, slot) => sum + slot.height + GAP_Y, -GAP_Y)
    let top = -height / 2
    for (const slot of stack) {
      y.set(slot.key, top + slot.height / 2)
      top += slot.height + GAP_Y
    }
  }
  return y
}

// Moves dots that share a gap apart, and keeps the group around the same height.
function spreadDots(dots: Point[]) {
  dots.sort((a, b) => a.y - b.y)
  const wanted = average(dots.map((dot) => dot.y))
  for (let i = 1; i < dots.length; i++) dots[i].y = Math.max(dots[i].y, dots[i - 1].y + DOT_SPACING)
  const shift = average(dots.map((dot) => dot.y)) - wanted
  dots.forEach((dot) => (dot.y -= shift))
}

export function layoutWorkflow(workflow: Workflow, loopEdges: Set<string>): Layout {
  const forward = workflow.hyperedges.filter((edge) => !loopEdges.has(edge.id))
  const columns = findColumns(workflow, forward)
  const slots = findSlots(workflow, forward, columns)
  const y = stackColumns(slots)

  const boxes = new Map(workflow.services.map(({ id }) => [id, { x: columnX(columns.get(id)!), y: y.get(id)! }]))
  const passes = new Map<string, Point[]>()
  for (const slot of slots) {
    const [line, column] = slot.key.split('@')
    if (column === undefined) continue
    const point = { x: columnX(slot.column), y: y.get(slot.key)! }
    passes.set(line, [...(passes.get(line) ?? []), point])
  }

  // Forward hyperedges: the dot goes in the gap to the right of the last source.
  const dots = new Map<string, Point>()
  const gaps = new Map<number, Point[]>()
  for (const edge of forward) {
    const column = lastSourceColumn(edge, columns)
    const sourceY = edge.sources.map((id) => (passes.get(lineId(edge.id, 'source', id))?.at(-1) ?? boxes.get(id)!).y)
    const targetY = edge.destinations.map((id) => (passes.get(lineId(edge.id, 'destination', id))?.[0] ?? boxes.get(id)!).y)
    const dot = { x: columnX(column) + (BOX.width + GAP_X) / 2, y: (average(sourceY) + average(targetY)) / 2 }
    dots.set(edge.id, dot)
    gaps.set(column, [...(gaps.get(column) ?? []), dot])
  }
  gaps.forEach(spreadDots)

  // Loop hyperedges run back below everything else, one lane each.
  const bottom = Math.max(0, ...slots.map((slot) => y.get(slot.key)! + slot.height / 2))
  workflow.hyperedges
    .filter((edge) => loopEdges.has(edge.id))
    .forEach((edge, lane) => {
      const x = [...edge.sources, ...edge.destinations].map((id) => boxes.get(id)!.x)
      dots.set(edge.id, { x: (Math.min(...x) + Math.max(...x)) / 2, y: bottom + 70 + lane * DOT_SPACING })
    })
  return { boxes, dots, passes }
}
