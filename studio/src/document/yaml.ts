import { isScalar, isSeq, parseDocument, Scalar, visit, type Document } from 'yaml'
import { project } from '../domain/validate'
import type { Fields } from './compare'

const ambiguousText = [
  /^(?:yes|no|on|off|true|false|null|~)$/i,
  /^\d{4}-\d{1,2}-\d{1,2}(?:[tT ].*)?$/,
  /^[+-]?(?:\d[\d_]*\.?[\d_]*|\.\d[\d_]*)(?:e[+-]?\d+)?$/i,
  /^[+-]?(?:0[xob][\da-f_]+|\.(?:nan|inf))$/i,
  /^[+-]?\d[\d_]*:\d[\d_:]*(?:\.\d*)?$/,
]

function checkScalar(node: Scalar, reasons: string[]) {
  const multiline = node.srcToken && 'source' in node.srcToken && node.srcToken.source.includes('\n')
  if (node.type === 'BLOCK_LITERAL' || node.type === 'BLOCK_FOLDED' || multiline) {
    reasons.push('Multiline scalar')
  }
  if (node.type !== 'PLAIN') return

  // Inspect spelling before accepting the resolved value. PyYAML treats some
  // YAML 1.2 strings as numbers, dates or booleans.
  const token = node.source ?? String(node.value)
  const value = node.value
  if (typeof value === 'bigint' && /^-?(0|[1-9]\d*)$/.test(token) && token !== '-0') return
  if (typeof value === 'number' && /^-?\d+\.\d+$/.test(token) && Number.isFinite(value) && !Object.is(value, -0)) return
  if (value === null && token === 'null') return
  if (typeof value === 'boolean' && token === String(value)) return
  if (typeof value === 'string' && !ambiguousText.some(pattern => pattern.test(token))) return
  throw new Error('Ambiguous or unsupported scalar ' + JSON.stringify(token) + ' at offset ' + (node.range?.[0] ?? '?'))
}

export function inspect(document: Document) {
  const reasons: string[] = []
  visit(document, {
    Node(_, node) {
      if (node.tag || 'anchor' in node && node.anchor) throw new Error('Tags and anchors are unsupported')
      if (isScalar(node)) checkScalar(node, reasons)
    },
    Alias() { throw new Error('Aliases are unsupported') },
    Pair(_, pair) {
      if (!isScalar(pair.key) || typeof pair.key.value !== 'string') throw new Error('Expected a string mapping key')
      if (pair.key.value === '<<' && pair.key.type === 'PLAIN') throw new Error('Merge keys are unsupported')
    },
  })
  const tree = document.toJS({ mapAsMap: true, maxAliasCount: 0 }) as Fields
  if (!(tree instanceof Map)) throw new Error('Expected a workflow mapping')
  const workflow = project(tree, reasons)
  for (const [i, edge] of workflow.edges.entries()) {
    for (const side of ['sources', 'destinations'] as const) {
      const list = document.getIn(['edges', i, side], true)
      if (!isSeq(list)) continue
      const hasComment = [list, ...list.items].some(item =>
        (isScalar(item) || isSeq(item)) && (item.comment != null || item.commentBefore != null))
      if (hasComment) {
        reasons.push(edge.key + ' has a comment on ' + side)
      }
    }
  }
  return { document, tree, workflow, reasons: [...new Set(reasons)] }
}

export function parse(bytes: Uint8Array) {
  const source = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes)
  const document = parseDocument(source, {
    version: '1.2', schema: 'core', intAsBigInt: true, keepSourceTokens: true, uniqueKeys: true, strict: true,
  })
  const diagnostic = document.errors[0] ?? document.warnings[0]
  if (diagnostic) throw new Error(diagnostic.message)
  if (document.directives.yaml.version !== '1.2') throw new Error('Expected YAML 1.2')
  return inspect(document)
}
