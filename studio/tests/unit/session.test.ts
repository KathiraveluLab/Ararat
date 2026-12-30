import { describe, expect, it } from 'vitest'
import { DocumentSession } from '../../src/document/adapter'
import { difference, expectedTree, requireMatch, type Fields } from '../../src/document/compare'
import { parse } from '../../src/document/yaml'
import { bytes, edits, fromText, load, text, variants } from './fixtures'

describe('U3 · controlled edits', () => {
  it('supports both sides, preserves order and undoes each edit independently', () => {
    const session = load()
    const target = { edge: 'edge:1', side: 'destinations' } as const
    session.edit({ ...target, kind: 'remove', service: 'node:5', revision: 0 })
    session.edit({ ...target, kind: 'add', service: 'node:5', revision: 1 })
    expect(session.changes).toEqual([])
    expect(session.exportBytes()).toEqual(bytes('reference'))
    session.edit({ ...target, kind: 'replace', service: 'node:3', previous: 'node:4', revision: 2 })
    expect(session.changes).toEqual([{ ...target, before: ['node:4', 'node:5'], after: ['node:3', 'node:5'], representationOnly: false }])
    session.undo()
    session.undo()
    expect(session.workflow.edges[0].destinations).toEqual(['node:4'])
    session.undo()
    expect(session.revision).toBe(6)
    expect(session.canUndo).toBe(false)
    expect(session.undo()).toBe(false)
    expect(session.exportBytes()).toEqual(bytes('reference'))
  })

  it('rejects invalid edits atomically and ignores a same-member replacement', () => {
    const session = load()
    const add = { ...edits[0], kind: 'add' } as const
    expect(() => session.edit({ ...add, revision: 1 })).toThrow(/Stale/)
    expect(() => session.edit({ ...add, edge: 'edge:99' })).toThrow(/Unknown hyperedge/)
    expect(() => session.edit({ ...add, service: 'node:99' })).toThrow(/Unknown service/)
    expect(() => session.edit({ ...add, service: 'node:1' })).toThrow(/Duplicate/)
    expect(() => session.edit({ ...add, service: 'node:4' })).toThrow(/Self-dependency/)
    expect(() => session.edit({ ...add, kind: 'remove' })).toThrow(/Missing member/)
    expect(session.edit({ ...add, kind: 'replace', previous: 'node:1', service: 'node:1' })).toBe(false)
    expect(session.canUndo).toBe(false)
    expect(session.revision).toBe(0)
    expect(session.exportBytes()).toEqual(bytes('reference'))
    session.edit({ ...add, kind: 'remove', service: 'node:1' })
    expect(() => session.edit({ ...add, kind: 'remove', service: 'node:0', revision: 1 })).toThrow(/last member/)
    session.undo()
    expect(() => session.edit(add)).toThrow(/Stale/)
  })

  it('rejects a longer cycle across hyperedges', () => {
    const session = fromText(`nodes: [{id: 1, name: A}, {id: 2, name: B}, {id: 3, name: C}]
edges:
  - {id: 1, label: First, sources: [1], destinations: [2]}
  - {id: 2, label: Second, sources: [2], destinations: [3]}`)
    expect(() => session.edit({ ...edits[0], service: 'node:3' })).toThrow(/Cyclic/)
    expect(session.canUndo).toBe(false)
  })

  it('tracks a changed scalar representation even when the normalized keys match', () => {
    const session = fromText(text('reference').replace('- 5\n    is_blocking', '- "05"\n    is_blocking'))
    session.edit(edits[1])
    session.edit({ ...edits[1], kind: 'add', revision: 1 })
    expect(session.changed).toBe(true)
    expect(session.changes[0].representationOnly).toBe(true)
    session.undo()
    session.undo()
    expect(session.changed).toBe(false)
  })
})

describe('U5 · export and preservation', () => {
  it.each(variants)('preserves %s byte-for-byte on open and undo', name => {
    const original = bytes(name)
    const session = new DocumentSession(original)
    original.fill(0)
    session.exportBytes().fill(0)
    expect(session.exportBytes()).toEqual(bytes(name))
    session.edit(edits[0])
    expect(session.exportBytes()).not.toEqual(bytes(name))
    session.undo()
    expect(session.exportBytes()).toEqual(bytes(name))
  })

  it.each(variants)('changes exactly the intended list in %s', name => {
    const baseline = parse(bytes(name)).tree
    const expected = [
      { edgeIndex: 0, side: 'sources', values: [0n, 1n, 2n] },
      { edgeIndex: 0, side: 'destinations', values: [4n] },
      { edgeIndex: 1, side: 'sources', values: [2n, 1n] },
    ] as const
    for (const [i, edit] of edits.entries()) {
      const session = load(name)
      session.edit(edit)
      const bytes = session.exportBytes()
      const change = expected[i]
      const result = expectedTree(baseline, [{ ...change, values: [...change.values] }])
      expect(difference(result, parse(bytes).tree)).toBeUndefined()
      expect(session.validate()).toEqual({ revision: 1, size: bytes.length, scope: 'local' })
    }
  })

  it('adds one line to the reference file when one source is added', () => {
    const session = load()
    session.edit(edits[0])
    expect(new TextDecoder().decode(session.exportBytes()))
      .toBe(text('reference').replace('      - 1\n', '      - 1\n      - 2\n'))
  })

  it('preserves nested JSON types and authored defaults across consecutive edits', () => {
    const input = text('settings').replace('edges:', '  - {id: 5, name: Extra}\n  - {id: 6, name: Target}\nedges:')
      .replace('is_blocking: 0', 'is_blocking: 0, is_feedback: null')
    const session = fromText(input)
    session.edit({ ...edits[0], edge: 'edge:2', service: 'node:5' })
    session.edit({ ...edits[0], edge: 'edge:2', side: 'destinations', service: 'node:6', revision: 1, kind: 'add' })
    const result = parse(session.exportBytes()).tree
    requireMatch(expectedTree(parse(new TextEncoder().encode(input)).tree, [
      { edgeIndex: 0, side: 'sources', values: [3n, 5n] },
      { edgeIndex: 0, side: 'destinations', values: [4n, 6n] },
    ]), result)
    expect(session.changes).toHaveLength(2)
    session.undo()
    expect(session.changes).toHaveLength(1)
  })

  it('protects the session from mutation through its projection', () => {
    const session = load()
    session.workflow.services[0].jsonInput!.clear()
    session.workflow.services[0].name = 'Changed'
    expect(session.workflow.services[0].name).toBe('Primary Optical Sensor')
    expect(session.workflow.services[0].jsonInput!.size).toBe(4)
    expect(session.exportBytes()).toEqual(bytes('reference'))
  })

  it('rejects unauthorized configuration changes and type or ordering drift', () => {
    const baseline = parse(bytes('settings')).tree
    const changes = [
      (tree: Fields) => tree.delete('workflow_name'),
      (tree: Fields) => tree.set('placement_policy', 'LATENCY_FIRST'),
      (tree: Fields) => (tree.get('nodes') as Fields[]).reverse(),
      (tree: Fields) => (tree.get('nodes') as Fields[])[0].set('json_io', false),
      (tree: Fields) => ((tree.get('nodes') as Fields[])[0].get('json_input') as Fields).set('items', []),
      (tree: Fields) => (tree.get('edges') as Fields[])[0].set('is_blocking', false),
      (tree: Fields) => (tree.get('edges') as Fields[])[0].set('sources', [3n, 3n]),
    ]
    for (const change of changes) {
      const candidate = structuredClone(baseline)
      change(candidate)
      expect(() => requireMatch(baseline, candidate)).toThrow(/Unexpected change/)
    }
    expect(difference(1n, 1)).toBeDefined()
    expect(difference(-0, 0)).toBeDefined()
    expect(difference(new Map(), new Map([['x', null]]))).toBeDefined()
    expect(difference(new Map([['x', true], ['y', false]]), new Map([['y', false], ['x', true]]))).toBeDefined()
  })
})
