import { describe, expect, it } from 'vitest'
import { connectionEdit, initialPositions, projectLinks, projectNodes } from '../../src/canvas/projection'
import { editProblem } from '../../src/domain/edits'
import { edits, fromText, load } from './fixtures'

describe('canvas projection', () => {
  it('projects services, junctions and incidence links without pairwise edges', () => {
    const { workflow } = load()
    const nodes = projectNodes(workflow)
    expect(nodes.filter(n => n.type === 'service').map(n => n.id)).toEqual(workflow.services.map(s => s.key))
    expect(nodes.filter(n => n.type === 'junction').map(n => n.id)).toEqual(['edge:1', 'edge:2'])
    const links = projectLinks(workflow)
    expect(links).toHaveLength(8)
    for (const { source, target } of links) expect(source.startsWith('edge:')).not.toBe(target.startsWith('edge:'))
  })

  it('gives each incoming hyperedge its own arrival point', () => {
    const offsets = projectLinks(load().workflow).filter(l => l.target === 'node:4').map(l => l.data!.offset)
    expect(new Set(offsets).size).toBe(2)
  })

  it('lays out sensors, junctions and targets in three columns', () => {
    const positions = initialPositions(load().workflow)
    const center = (id: string) => positions[id].x + (id.startsWith('edge:') ? 88 : 104)
    expect(['node:0', 'node:1', 'node:2', 'node:3'].map(center)).toEqual([0, 0, 0, 0])
    expect(['edge:1', 'edge:2'].map(center)).toEqual([300, 300])
    expect(['node:4', 'node:5'].map(center)).toEqual([600, 600])
  })

  it('places every vertex of a cyclic read-only workflow', () => {
    const { workflow } = fromText(`nodes: [{id: 1, name: A}, {id: 2, name: B}]
edges:
  - {id: 1, label: Out, sources: [1], destinations: [2]}
  - {id: 2, label: Back, sources: [2], destinations: [1]}`)
    const positions = initialPositions(workflow)
    expect(Object.keys(positions)).toHaveLength(4)
    expect(Object.values(positions).every(p => Number.isFinite(p.x) && Number.isFinite(p.y))).toBe(true)
  })
})

describe('canvas connections', () => {
  it('maps both directions to the same commands as the inspector', () => {
    expect(connectionEdit('node:2', 'edge:1')).toEqual({ kind: 'add', edge: 'edge:1', side: 'sources', service: 'node:2' })
    expect(connectionEdit('edge:1', 'node:3')).toEqual({ kind: 'add', edge: 'edge:1', side: 'destinations', service: 'node:3' })
    expect(() => connectionEdit('node:0', 'node:4')).toThrow(/junction/)
    expect(() => connectionEdit('edge:1', 'edge:2')).toThrow(/only to services/)
  })

  it('explains the edits that the session would reject', () => {
    const { workflow } = load()
    const add = { kind: 'add', edge: 'edge:1', side: 'sources' } as const
    for (const edit of edits) expect(editProblem(workflow, edit)).toBeUndefined()
    expect(editProblem(workflow, { ...add, service: 'node:1' })).toMatch(/Duplicate/)
    expect(editProblem(workflow, { ...add, service: 'node:4' })).toMatch(/Self-dependency/)
    const chain = fromText(`nodes: [{id: 1, name: A}, {id: 2, name: B}, {id: 3, name: C}]
edges:
  - {id: 1, label: First, sources: [1], destinations: [2]}
  - {id: 2, label: Second, sources: [2], destinations: [3]}`)
    expect(editProblem(chain.workflow, { ...add, service: 'node:3' })).toMatch(/Cyclic/)
    expect(() => chain.edit({ ...add, service: 'node:3', revision: 0 })).toThrow(/Cyclic/)
  })
})
