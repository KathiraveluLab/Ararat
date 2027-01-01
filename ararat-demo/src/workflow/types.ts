// Node IDs are kept as text because Ararat allows 64-bit IDs, which JavaScript numbers cannot hold.
export interface Service {
  id: string
  name: string
  platform: string
  joinMode: 'ALL' | 'ANY'
  jsonFields: Record<string, unknown> // the outputs the node promises, such as { gain: 'number' }
}

export interface Hyperedge {
  id: string
  label: string
  sources: string[]
  destinations: string[]
  blocking: boolean
  feedback?: boolean // undefined means the file does not say, so Ararat decides
}

export interface Workflow {
  name: string
  services: Service[]
  hyperedges: Hyperedge[]
}

export type Side = 'source' | 'destination'
