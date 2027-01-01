import type { Hyperedge } from './types'

interface Arrow {
  to: string
  edge: Hyperedge
}

function byId(a: string, b: string) {
  return BigInt(a) < BigInt(b) ? -1 : 1
}

function arrowsFrom(edges: Hyperedge[]): Map<string, Arrow[]> {
  const arrows = new Map<string, Arrow[]>()
  for (const edge of edges) {
    for (const id of [...edge.sources, ...edge.destinations]) {
      if (!arrows.has(id)) arrows.set(id, [])
    }
    for (const from of edge.sources) {
      for (const to of edge.destinations) arrows.get(from)!.push({ to, edge })
    }
  }
  return arrows
}

function isInLoop(edge: Hyperedge, arrows: Map<string, Arrow[]>): boolean {
  const reached = new Set(edge.destinations)
  for (const id of reached) {
    for (const arrow of arrows.get(id)!) reached.add(arrow.to) // a Set loop also visits what is added
  }
  return edge.sources.some((id) => reached.has(id))
}

// Walks along the arrows. Meeting a node that is already on the path means a loop closes there.
function walkOnce(edges: Hyperedge[], loopEdges: Set<string>) {
  const arrows = arrowsFrom(edges.filter((edge) => !loopEdges.has(edge.id)))
  const closing = new Set<string>()
  const replacements = new Set<string>()
  const path: string[] = []
  const pathEdges: Hyperedge[] = []
  const done = new Set<string>()

  // The closing edge says is_feedback: false, so use the nearest earlier edge of the loop.
  function replace(loop: Hyperedge[]) {
    if (loop.some((edge) => replacements.has(edge.id))) return
    const choice = loop.reverse().find((edge) => edge.feedback === undefined)
    if (!choice) throw new Error('This makes a loop where every hyperedge has is_feedback: false, so it could never start.')
    replacements.add(choice.id)
  }

  function visit(id: string) {
    path.push(id)
    for (const { to, edge } of arrows.get(id)!) {
      const position = path.indexOf(to)
      if (position >= 0) {
        if (edge.feedback === undefined) closing.add(edge.id)
        else replace(pathEdges.slice(position))
      } else if (!done.has(to)) {
        pathEdges.push(edge)
        visit(to)
        pathEdges.pop()
      }
    }
    path.pop()
    done.add(id)
  }

  const ids = [...arrows.keys()].sort(byId)
  const targets = new Set([...arrows.values()].flat().map((arrow) => arrow.to))
  for (const id of [...ids.filter((id) => !targets.has(id)), ...ids]) {
    if (!done.has(id)) visit(id)
  }
  return { closing, replacements }
}

// The IDs of the hyperedges that close a loop. Gives the same answer as detect_feedback_edges
// in Ararat's scripts/northbound_api.py.
export function findLoopEdges(edges: Hyperedge[]): Set<string> {
  const arrows = arrowsFrom(edges)
  const loopEdges = new Set<string>()
  for (const edge of edges) {
    if (edge.feedback !== true) continue
    if (!isInLoop(edge, arrows)) throw new Error(`${edge.label} has is_feedback: true, so it must stay part of a loop.`)
    loopEdges.add(edge.id)
  }
  while (true) {
    const { closing, replacements } = walkOnce(edges, loopEdges)
    if (replacements.size === 0) return new Set([...loopEdges, ...closing])
    replacements.forEach((id) => loopEdges.add(id))
  }
}
