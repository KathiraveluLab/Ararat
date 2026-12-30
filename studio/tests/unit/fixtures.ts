import { readFileSync } from 'node:fs'
import { DocumentSession } from '../../src/document/adapter'
import type { Edit } from '../../src/domain/edits'

export const variants = ['reference', 'crlf', 'unicode', 'unicode_crlf', 'bom', 'no_final_lf']
export const bytes = (name: string) => new Uint8Array(readFileSync(new URL('../fixtures/' + name + '.yaml', import.meta.url)))
export const load = (name = 'reference') => new DocumentSession(bytes(name))
export const fromText = (text: string) => new DocumentSession(new TextEncoder().encode(text))
export const text = (name: string) => new TextDecoder().decode(bytes(name))

export const edits: Edit[] = [
  { kind: 'add', edge: 'edge:1', side: 'sources', service: 'node:2', revision: 0 },
  { kind: 'remove', edge: 'edge:1', side: 'destinations', service: 'node:5', revision: 0 },
  { kind: 'replace', edge: 'edge:2', side: 'sources', previous: 'node:3', service: 'node:1', revision: 0 },
]
