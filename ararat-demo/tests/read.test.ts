import { describe, expect, it } from 'vitest'
import { readWorkflow } from '../src/workflow/read'
import { parseYaml, writeYaml } from '../src/workflow/yaml'
import { fusion, load, names, small } from './files'

describe('files in workflows/', () => {
  it.each(names)('%s keeps its data and comments when it is written again', (name: string) => {
    const text = load(name)
    const written = writeYaml(parseYaml(text), text)
    const comments = (yaml: string) => yaml.match(/#.*/g)
    expect(readWorkflow(written)).toEqual(readWorkflow(text))
    expect(parseYaml(written).toJS()).toEqual(parseYaml(text).toJS())
    expect(comments(written)).toEqual(comments(text))
  })

  it('reads the fusion workflow', () => {
    const { services, hyperedges } = readWorkflow(fusion)
    expect(services).toHaveLength(6)
    expect(services.filter((service) => service.joinMode === 'ANY').map((service) => service.id)).toEqual(['4', '5'])
    expect(hyperedges.map((edge) => [edge.sources, edge.destinations])).toEqual([
      [['0', '1'], ['4', '5']],
      [['2', '3'], ['4', '5']],
    ])
  })
})

it('writes every value as it was typed', () => {
  const text = `on_word: on
quoted: "on"
time: 12:30
exponent: 1.5e+6
decimals: 1.50
hex: 0x1F
big: 9223372036854775807
date: 2027-01-02
letter: "y"
empty: ~
`
  expect(writeYaml(parseYaml(text), text)).toBe(text)
})

it('quotes text that YAML 1.2 would read as a number', () => {
  expect(writeYaml(parseYaml('rate: 1.5e6\n'), '')).toBe('rate: "1.5e6"\n') // PyYAML reads both as text
})

describe('files that Ararat would not accept', () => {
  it.each([
    ['not YAML', 'nodes: [', 'not valid YAML'],
    ['no nodes', 'edges: []', 'needs a "nodes" list'],
    ['empty list', small('source: 0\n    destinations: []'), 'at least one node'],
    ['repeated node', small('sources: [0, "0"]\n    destinations: [1]'), 'same node twice'],
    ['missing node', small('source: 0\n    destinations: [9]'), 'node 9, which does not exist'],
    ['true as an id', small('source: true\n    destinations: [1]'), 'must be a whole number'],
    ['text is_blocking', small('source: 0\n    destinations: [1]\n    is_blocking: "true"'), 'is_blocking must be'],
    ['is_blocking 2', small('source: 0\n    destinations: [1]\n    is_blocking: 2'), 'is_blocking must be'],
    ['is_feedback 0', small('source: 0\n    destinations: [1]\n    is_feedback: 0'), 'is_feedback must be'],
    ['feedback without a loop', small('source: 0\n    destinations: [1]\n    is_feedback: true'), 'part of a loop'],
    ['loop with only false', small('source: 0\n    destinations: [0]\n    is_feedback: false'), 'could never start'],
    ['unquoted on', small('source: 0\n    destinations: [1]').replace('LINK', 'on'), 'label must be text'],
    ['bad join_mode', small('source: 0\n    destinations: [1]', 'join_mode: SOME'), 'ALL or ANY'],
    ['json_input alone', small('source: 0\n    destinations: [1]', 'json_input: {a: 1}'), 'needs json_io'],
  ])('%s', (_name, text, message) => {
    expect(() => readWorkflow(text)).toThrow(message)
  })
})

it('keeps the three states of is_feedback apart', () => {
  const read = (value: string) => readWorkflow(small(`source: 0\n    destinations: [1, 0]${value}`)).hyperedges[0].feedback
  expect(read('')).toBeUndefined()
  expect(read('\n    is_feedback: true')).toBe(true)
  expect(readWorkflow(small('source: 0\n    destinations: [1]\n    is_feedback: false')).hyperedges[0].feedback).toBe(false)
})
