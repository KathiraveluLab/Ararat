import { describe, expect, it } from 'vitest'
import { DocumentSession } from '../../src/document/adapter'
import { configuredInput } from '../../src/domain/producers'
import { load, text, fromText, edits, bytes } from './fixtures'
import scalars from '../fixtures/scalar-results.json'

describe('U1 · import and identity', () => {
  it('preserves the exact IDs and distinguishes namespaces', () => {
    const session = load('ids')
    const graph = session.workflow
    expect(graph.services.map(s => s.id)).toEqual([
      '9223372036854775807', '9007199254740993', '-9223372036854775808', '9007199254740992', '7',
    ])
    expect(graph.edges[0].sources).toEqual(['node:9007199254740993', 'node:-9223372036854775808'])
    expect(graph.edges[0].destinations).toEqual(['node:9223372036854775807', 'node:9007199254740992'])
    expect(graph.edges[1].sources).toEqual(['node:7'])
    expect(graph.edges[0].key).toBe('edge:9223372036854775807')
    expect(session.readOnlyReasons).toContain('edges[1] uses legacy source')
    expect(session.exportBytes()).toEqual(bytes('ids'))
  })

  it('edits a separate explicit-list copy and preserves quoted ID style', () => {
    const session = fromText(text('ids').replace('source: "007"', 'sources: ["007"]'))
    session.edit({ ...edits[0], edge: 'edge:9223372036854775807', service: 'node:7' })
    const output = new TextDecoder().decode(session.exportBytes())
    expect(output).toContain('sources: [9007199254740993, "-9223372036854775808", "007"]')
    expect(fromText(output).workflow.edges[0].sources.at(-1)).toBe('node:7')
  })

  it.each(['true', '1.0', '"1.0"', '9223372036854775808', '-9223372036854775809', '"-9223372036854775809"', '"01"'])(
    'rejects invalid or colliding ID %s', id => {
      expect(() => fromText(text('reference').replace('id: 0', 'id: ' + id))).toThrow()
    },
  )

  it.each(scalars.map(({ token }) => token))('checks archived scalar %s', token => {
    const input = text('settings').replace('items: [1,', 'items: [' + token + ',')
    const open = () => fromText(input)
    if (['yes', 'no', 'on', 'Off', '012', '0o12', '2026-12-29', '1e3', '-0.0'].includes(token)) {
      expect(open).toThrow(/Ambiguous/)
    } else {
      expect(open().readOnlyReasons).toEqual([])
    }
  })

  it.each([
    'nodes: [', 'nodes: []\nnodes: []', 'nodes: []\n---\nedges: []',
    '%YAML 1.1\n---\nnodes: []\nedges: []', 'nodes: &a []\nedges: *a',
    'nodes: !!seq []\nedges: []', 'nodes: []\nedges: []\n<<: {}', '1: value',
    'nodes: []\nedges: []\nextra: .inf', 'nodes: []\nedges: []\nextra: .nan',
    'nodes: []\nedges: []\nextra:', 'nodes: []\nedges: []\nextra: 1_000',
  ])('rejects unsupported input %s', input => expect(() => fromText(input)).toThrow())

  it('rejects invalid bytes and a null label', () => {
    expect(() => new DocumentSession(new Uint8Array([0xc3, 0x28]))).toThrow()
    expect(() => load('rejected-label')).toThrow(/Ambiguous.*Null/)
    expect(() => fromText(text('rejected-label').replace('label: Null', 'label: null'))).toThrow(/label must be a string/)
  })

  it.each([
    ['- 1\n    destinations', '- "0"\n    destinations'],
    ['- 4\n      - 5', '- 99'], ['sources:\n      - 0\n      - 1', 'sources: []'],
    ['is_blocking: 1', 'is_blocking: "1"'], ['is_blocking: 1', 'is_feedback: 0'],
    ['sources:', 'source: 0\n    sources:'], ['json_io: true', 'json_io: 1'],
    ['json_fields: {anomaly_score: number, confidence: number, modality: string}', 'json_fields: {}'],
    ['json_io: true', 'json_io: false'], ['platform: local', 'platform: unsupported'],
    ['placement_policy: LATENCY_FIRST', 'placement_policy: UNKNOWN'], ['join_mode: ANY', 'join_mode: invalid'],
  ])('rejects invalid field %s', (before, after) => {
    expect(() => fromText(text('reference').replace(before, after))).toThrow()
  })

  it.each([
    ['workflow_name:', 'custom: value\nworkflow_name:'],
    ['is_blocking: 1', 'is_feedback: false'],
    ['- 0\n      - 1', '- 0 # endpoint\n      - 1'],
    ['name: Primary Optical Sensor', 'name: |\n      Primary Optical Sensor'],
    ['- 4\n      - 5', '- 0\n      - 5'],
  ])('opens read-only and retains original bytes for %s', (before, after) => {
    const input = text('reference').replace(before, after)
    const session = fromText(input)
    expect(session.readOnlyReasons.length).toBeGreaterThan(0)
    expect(() => session.edit(edits[0])).toThrow(/Read-only/)
    expect(session.exportBytes()).toEqual(new TextEncoder().encode(input))
  })

  it('keeps missing, null and false distinct', () => {
    const session = load('optional')
    expect(session.workflow.edges.map(e => e.feedback)).toEqual([undefined, null, false])
    expect(session.workflow.policy).toBe('LATENCY_FIRST')
    expect(session.exportBytes()).toEqual(bytes('optional'))
  })
})

describe('U2 · hypergraph', () => {
  it('projects the two junctions and eight directed incidences', () => {
    const session = load()
    expect(session.workflow.services.map(n => n.joinMode)).toEqual(['ALL', 'ALL', 'ALL', 'ALL', 'ANY', 'ANY'])
    expect(session.workflow.edges.map(e => e.key)).toEqual(['edge:1', 'edge:2'])
    expect(session.links.map(l => [l.from, l.to])).toEqual([
      ['node:0', 'edge:1'], ['node:1', 'edge:1'], ['edge:1', 'node:4'], ['edge:1', 'node:5'],
      ['node:2', 'edge:2'], ['node:3', 'edge:2'], ['edge:2', 'node:4'], ['edge:2', 'node:5'],
    ])
    expect(new Set(session.links.map(l => l.key)).size).toBe(8)
  })

  it('does not merge duplicate labels', () => {
    const s = fromText(text('reference').replace('BACKUP_COHORT_FUSION', 'PRIMARY_COHORT_FUSION'))
    expect(s.workflow.edgeByKey.size).toBe(2)
  })
})

describe('U4 · configured inputs', () => {
  it.each([[0, 4, 4], [1, 4, 2], [2, 3, 3]])('isolates the producer impact of edit %i', (i, a, b) => {
    const session = load()
    session.edit(edits[i])
    const graph = session.workflow
    expect(configuredInput(graph, 'node:4').producers).toHaveLength(a)
    expect(configuredInput(graph, 'node:5').producers).toHaveLength(b)
    expect(configuredInput(graph, 'node:5').delivery).toBe('unknown')
    expect(configuredInput(graph, 'node:5').shape).toBe('id-keyed')
  })

  it('distinguishes fallback, disabled, raw and keyed inputs', () => {
    const graph = load('settings').workflow
    expect(configuredInput(graph, 'node:3')).toMatchObject({ shape: 'fallback', fallback: 'starting-input' })
    expect(configuredInput(graph, 'node:4')).toMatchObject({ shape: 'raw', fallback: 'starting-input' })
    expect(configuredInput(load('optional').workflow, 'node:2').shape).toBe('disabled')
    expect(configuredInput(load().workflow, 'node:5').fallback).toBe('no-input')
  })

  it('counts a producer once and excludes silent sources', () => {
    const input = text('settings').replace('edges:', '  - {id: 7, name: Silent}\nedges:')
      .replace('sources: [3]', 'sources: [3, 7]') + '  - {id: 8, label: Again, sources: [3], destinations: [4]}\n'
    expect(configuredInput(fromText(input).workflow, 'node:4')).toMatchObject({ producers: ['node:3'], shape: 'raw' })
  })
})
