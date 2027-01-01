import { describe, expect, it } from 'vitest'
import { BOX, DOT, layoutWorkflow } from '../src/canvas/layout'
import { addEndpoint } from '../src/workflow/edit'
import { findLoopEdges } from '../src/workflow/loops'
import { readWorkflow } from '../src/workflow/read'
import { fusion, load, names } from './files'

function checkLayout(text: string) {
  const workflow = readWorkflow(text)
  const loopEdges = findLoopEdges(workflow.hyperedges)
  const { boxes, dots, passes } = layoutWorkflow(workflow, loopEdges)
  const areas = [
    ...[...boxes.values()].map((box) => ({ ...box, ...BOX })),
    ...[...dots.values()].map((dot) => ({ ...dot, width: DOT, height: DOT })),
    ...[...passes.values()].flat().map((pass) => ({ ...pass, width: BOX.width, height: 1 })),
  ]
  areas.forEach((a, i) => {
    for (const b of areas.slice(i + 1)) {
      const overlap = Math.abs(a.x - b.x) < (a.width + b.width) / 2 && Math.abs(a.y - b.y) < (a.height + b.height) / 2
      expect(overlap).toBe(false)
    }
  })
  for (const edge of workflow.hyperedges) {
    const x = dots.get(edge.id)!.x
    const sources = edge.sources.map((id) => boxes.get(id)!.x)
    const destinations = edge.destinations.map((id) => boxes.get(id)!.x)
    if (loopEdges.has(edge.id)) {
      expect(x).toBeGreaterThanOrEqual(Math.min(...sources, ...destinations))
      expect(x).toBeLessThanOrEqual(Math.max(...sources, ...destinations))
    } else {
      expect(x).toBeGreaterThan(Math.max(...sources))
      expect(x).toBeLessThan(Math.min(...destinations))
    }
  }
}

describe('layout', () => {
  it.each(names)('%s: nothing overlaps and each junction is between its nodes', (name: string) => {
    checkLayout(load(name))
  })

  it('still holds after edits that add long lines and loops', () => {
    checkLayout(addEndpoint(fusion, '1', 'destination', '2'))
    checkLayout(addEndpoint(addEndpoint(fusion, '1', 'destination', '3'), '2', 'source', '4'))
    checkLayout(addEndpoint(load('carbon_aware_eo.yaml'), '1', 'destination', '5'))
    checkLayout(addEndpoint(load('neuromodulation.yaml'), '1', 'destination', '3'))
  })
})
