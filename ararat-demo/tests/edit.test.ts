import { describe, expect, it } from 'vitest'
import { changedConnections, changedLines } from '../src/workflow/diff'
import { addEndpoint, removeEndpoint } from '../src/workflow/edit'
import { readWorkflow } from '../src/workflow/read'
import { parseYaml } from '../src/workflow/yaml'
import { fusion, load, names, small } from './files'

const diff = (before: string, after: string) =>
  changedLines(before, after).map((change) => (change.kind === 'added' ? '+' : '-') + change.text.trim())

const comments = (text: string) => text.match(/#.*/g) ?? []
const nodesOf = (text: string) => parseYaml(text).toJS().nodes

describe('adding and removing', () => {
  it('adds a source with one new line', () => {
    expect(diff(fusion, addEndpoint(fusion, '1', 'source', '2'))).toEqual(['+- 2'])
  })

  it('removes a destination with one line less', () => {
    expect(diff(fusion, removeEndpoint(fusion, '2', 'destination', '5'))).toEqual(['-- 5'])
  })

  it('adds and removes in both list styles', () => {
    const flow = small('sources: [0, 1]\n    destinations: [2]')
    expect(diff(flow, removeEndpoint(flow, '1', 'source', '0'))).toEqual(['-sources: [0, 1]', '+sources: [1]'])
    expect(diff(flow, addEndpoint(flow, '1', 'destination', '1'))).toEqual(['-destinations: [2]', '+destinations: [2, 1]'])
  })

  it('keeps "source: 0" until a second source is added', () => {
    const block = small('source: 0\n    destinations:\n      - 1')
    expect(addEndpoint(block, '1', 'destination', '2')).toContain('source: 0')
    expect(diff(block, addEndpoint(block, '1', 'source', '2'))).toEqual(['-source: 0', '+sources:', '+- 0', '+- 2'])

    const flow = small('source: 0  # camera\n    destinations: [1]')
    expect(diff(flow, addEndpoint(flow, '1', 'source', '2'))).toEqual(['-source: 0  # camera', '+sources: [0, 2] # camera'])
  })

  it('keeps "sources: [0]" as a list', () => {
    const text = small('sources: [0, 1]\n    destinations: [2]')
    expect(removeEndpoint(text, '1', 'source', '1')).toContain('sources: [0]')
  })
})

describe('what an edit must not touch', () => {
  it.each(names)('%s: comments, nodes and other fields survive adding a source', (name) => {
    const before = load(name)
    const edge = readWorkflow(before).hyperedges[0]
    const newSource = readWorkflow(before).services.find((service) => !edge.sources.includes(service.id))!.id
    const after = addEndpoint(before, edge.id, 'source', newSource)
    expect(comments(after)).toEqual(comments(before))
    expect(nodesOf(after)).toEqual(nodesOf(before)) // includes json_io, json_fields and json_input
    expect(readWorkflow(after).hyperedges[0].sources).toEqual([...edge.sources, newSource])
    expect(readWorkflow(after).hyperedges.slice(1)).toEqual(readWorkflow(before).hyperedges.slice(1))
  })

  it('keeps comments around a removed line, unknown fields, key order and is_feedback', () => {
    const before = small(`owner: team-a  # unknown field
    # who sends
    sources:
      # first
      - 0
      # second
      - 1
    destinations: [2]
    is_blocking: false`)
    const after = removeEndpoint(removeEndpoint(addEndpoint(before, '1', 'source', '2'), '1', 'source', '1'), '1', 'source', '0')
    expect(comments(after).map((text) => text.trim()).sort()).toEqual(comments(before).map((text) => text.trim()).sort())
    expect(Object.keys(parseYaml(after).toJS().edges[0])).toEqual(['id', 'label', 'owner', 'sources', 'destinations', 'is_blocking'])
  })

  it('does not reindent a file whose lists start at the left', () => {
    const before = 'nodes:\n- id: 0\n  name: A\n- id: 1\n  name: B\nedges:\n- id: 1\n  label: X\n  source: 0\n  destinations:\n  - 1\n'
    expect(diff(before, addEndpoint(before, '1', 'destination', '0'))).toEqual(['+- 0'])
  })

  it('shows only the edited line for a file with Windows line endings', () => {
    const windows = fusion.replaceAll('\n', '\r\n')
    expect(diff(windows, addEndpoint(windows, '1', 'source', '2'))).toEqual(['+- 2'])
  })

  it('keeps 64-bit node IDs exact', () => {
    const big = '9223372036854775807'
    const text = small('source: 0\n    destinations: [1]').replace('id: 2', `id: ${big}`)
    expect(addEndpoint(text, '1', 'destination', big)).toContain(`destinations: [1, ${big}]`)
  })
})

describe('refused edits', () => {
  const oneToOne = small('source: 0\n    destinations: [1]')
  it.each([
    ['repeated source', () => addEndpoint(fusion, '1', 'source', '0'), 'already a source of PRIMARY_COHORT_FUSION'],
    ['repeated destination', () => addEndpoint(fusion, '1', 'destination', '4'), 'already a destination'],
    ['last source', () => removeEndpoint(oneToOne, '1', 'source', '0'), 'needs at least one source'],
    ['last destination', () => removeEndpoint(oneToOne, '1', 'destination', '1'), 'needs at least one destination'],
    ['missing node', () => addEndpoint(fusion, '1', 'source', '99'), 'node 99, which does not exist'],
    [
      'is_feedback: true left outside a loop',
      () => removeEndpoint(small('source: 0\n    destinations: [0, 1]\n    is_feedback: true'), '1', 'destination', '0'),
      'must stay part of a loop',
    ],
    [
      'loop with only is_feedback: false',
      () => addEndpoint(small('source: 0\n    destinations: [1]\n    is_feedback: false'), '1', 'destination', '0'),
      'could never start',
    ],
    [
      'list shared with an anchor',
      () => addEndpoint(small('source: 0\n    destinations: &both [1]\n    copy: *both'), '1', 'destination', '2'),
      'change it by hand',
    ],
  ])('%s', (_name, edit, message) => {
    expect(edit).toThrow(message)
  })
})

it('names the connections that changed', () => {
  const edited = removeEndpoint(addEndpoint(fusion, '1', 'source', '2'), '2', 'destination', '5')
  expect(changedConnections(readWorkflow(fusion), readWorkflow(edited))).toEqual([
    'PRIMARY_COHORT_FUSION: added source 2',
    'BACKUP_COHORT_FUSION: removed destination 5',
  ])
  expect(changedConnections(readWorkflow(fusion), readWorkflow(fusion))).toEqual([])
})

it.each(names)('%s keeps Windows line endings after an edit', (name) => {
  const text = load(name)
  const withWindowsEndings = (yaml: string) => yaml.replaceAll('\n', '\r\n')
  const edit = (yaml: string) => addEndpoint(yaml, '1', 'destination', '3')
  expect(edit(withWindowsEndings(text))).toBe(withWindowsEndings(edit(text)))
})
