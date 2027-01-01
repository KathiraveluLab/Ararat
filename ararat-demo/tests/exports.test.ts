// Writes edited files to exports/ for scripts/check_exports.py.
// Left out of the type check, because Node's types are not installed.
import { mkdirSync, rmSync, writeFileSync } from 'node:fs'
import { expect, it } from 'vitest'
import { layoutWorkflow } from '../src/canvas/layout'
import { toLines } from '../src/canvas/toFlow'
import { addEndpoint, removeEndpoint } from '../src/workflow/edit'
import { findLoopEdges } from '../src/workflow/loops'
import { readWorkflow } from '../src/workflow/read'
import { load, names } from './files'

// The connections as they are drawn, taken from the lines on the canvas.
function drawnConnections(text) {
  const workflow = readWorkflow(text)
  const loopEdges = findLoopEdges(workflow.hyperedges)
  const lines = toLines(workflow, layoutWorkflow(workflow, loopEdges), loopEdges, new Set())
  return lines.map(({ data }) => [data.edgeId, data.side, data.nodeId])
}

// Every possible single edit: disconnect what is connected, and connect what is not.
function possibleEdits(text) {
  const { services, hyperedges } = readWorkflow(text)
  return hyperedges.flatMap((edge) =>
    ['source', 'destination'].flatMap((side) =>
      services.map(({ id }) => () => {
        const isConnected = (side === 'source' ? edge.sources : edge.destinations).includes(id)
        try {
          return (isConnected ? removeEndpoint : addEndpoint)(text, edge.id, side, id)
        } catch {
          return undefined // refused, so there is nothing to export
        }
      }),
    ),
  )
}

function chainOfEdits(text) {
  const results = [text]
  for (let step = 1; step <= 25; step++) {
    const edits = possibleEdits(text)
    text = edits[(step * 7) % edits.length]() ?? text
    results.push(text)
  }
  return results
}

it('writes an export for every single edit, and for a chain of edits', () => {
  rmSync('exports', { recursive: true, force: true })
  mkdirSync('exports')
  for (const name of names) {
    const original = load(name)
    const single = possibleEdits(original).map((edit) => edit())
    const exported = [...single, ...chainOfEdits(original)].filter((text) => text !== undefined)
    exported.forEach((text, index) => {
      const path = `exports/${name.replace('.yaml', '')}-${index}`
      writeFileSync(`${path}.yaml`, text)
      writeFileSync(`${path}.json`, JSON.stringify({ original: name, lines: drawnConnections(text) }))
    })
    expect(exported.length).toBeGreaterThan(20)
  }
})
