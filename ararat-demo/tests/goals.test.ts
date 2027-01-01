import { describe, expect, it } from 'vitest'
import { addEndpoint, removeEndpoint } from '../src/workflow/edit'
import { readWorkflow } from '../src/workflow/read'
import { load } from './files'

// Node 0 and 1 form a loop, and hyperedge 2 closes it.
const loop = (goal: string) => `nodes:
  - {id: 0, name: A}
  - {id: 1, name: B, platform: local, image: b.py, json_io: true, json_fields: {error: number, state: string}}
edges:
  - {id: 1, label: GO, source: 0, destinations: [1]}
  - {id: 2, label: BACK, source: 1, destinations: [0], ${goal}}
`

describe('goals that Ararat accepts', () => {
  it.each([
    'max_rounds: 5',
    'until: {field: error, at_most: 0.01}',
    'until: {field: error, at_least: 1, at_most: 2}, max_rounds: 20',
    'until: {field: error, settles_within: 0.5}',
    'until: {field: state, equals: DONE}',
    'until: {node: 1, field: error, equals: 3}',
    'until: ~, max_rounds: ~',
  ])('%s', (goal) => {
    expect(() => readWorkflow(loop(goal))).not.toThrow()
  })
})

describe('goals that Ararat refuses', () => {
  it.each([
    ['max_rounds: 0', 'at least 1'],
    ['max_rounds: "5"', 'at least 1'],
    ['until: done', 'must be a mapping'],
    ['until: {field: error, below: 1}', 'unknown key "below"'],
    ['until: {at_most: 1}', 'must name an output field'],
    ['until: {field: error}', 'either equals or a limit'],
    ['until: {field: error, equals: 1, at_most: 1}', 'either equals or a limit'],
    ['until: {field: error, equals: [1]}', 'equals must be'],
    ['until: {field: error, at_most: "1"}', 'at_most must be a number'],
    ['until: {field: error, at_least: 2, at_most: 1}', 'above at_most'],
    ['until: {field: error, settles_within: -1}', 'below 0'],
    ['until: {node: 0, field: error, at_most: 1}', 'node 0, so that node must be a source'],
    ['until: {field: speed, at_most: 1}', 'does not have it in json_fields'],
    ['until: {field: state, at_most: 1}', 'with a number, but it is a string'],
  ])('%s', (goal, message) => {
    expect(() => readWorkflow(loop(goal))).toThrow(message)
  })

  it('a goal on a hyperedge that closes no loop', () => {
    const text = loop('max_rounds: 5').replace('destinations: [1]}', 'destinations: [1], max_rounds: 5}')
    expect(() => readWorkflow(text)).toThrow('GO sets until or max_rounds')
  })
})

describe('edits of a loop with a goal', () => {
  const text = load('carbon_aware_eo.yaml') // CALIBRATION_FEEDBACK goes from 5 to 0 and checks a field of node 5

  it('refuses a second source, because the goal does not name a node', () => {
    expect(() => addEndpoint(text, '6', 'source', '4')).toThrow('can have only one source')
  })

  it('allows it when the goal names the node', () => {
    const named = text.replace('until: {field:', 'until: {node: 5, field:')
    const edited = addEndpoint(named, '6', 'source', '4')
    expect(readWorkflow(edited).hyperedges[5].sources).toEqual(['5', '4'])
    expect(() => removeEndpoint(edited, '6', 'source', '5')).toThrow('node 5, so that node must be a source')
  })

  it('still allows a second destination', () => {
    expect(addEndpoint(text, '6', 'destination', '2')).toContain('until: {field: feedback_status, equals: CALIBRATED}')
  })
})
