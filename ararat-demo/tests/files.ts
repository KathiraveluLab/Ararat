import { samples } from '../src/samples'

export const names = samples.map((sample) => sample.name)
export const load = (name: string) => samples.find((sample) => sample.name === name)!.text
export const fusion = load('multisource_fusion.yaml')

// Two nodes and one hyperedge, with room to add or change fields.
export const small = (edgeFields: string, nodeFields = '') => `nodes:
  - id: 0
    name: A
  - id: 1
    name: B
  - id: 2
    name: C${nodeFields && `\n    ${nodeFields}`}
edges:
  - id: 1
    label: LINK
    ${edgeFields}
`
