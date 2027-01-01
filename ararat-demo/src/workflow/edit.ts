import { isMap, isScalar, isSeq, Scalar, YAMLSeq } from 'yaml'
import type { Document, Node, YAMLMap } from 'yaml'
import { readWorkflow } from './read'
import type { Side } from './types'
import { parseYaml, writeYaml } from './yaml'

const SHARED = 'This part of the file is shared with a YAML anchor (&name). Please change it by hand.'

function findEdge(doc: Document, text: string, edgeId: string) {
  const { hyperedges } = readWorkflow(text)
  const index = hyperedges.findIndex((edge) => edge.id === edgeId)
  const map = doc.getIn(['edges', index], true)
  if (!isMap(map) || map.anchor) throw new Error(SHARED)
  return { edge: hyperedges[index], map }
}

function getList(map: YAMLMap, key: string): YAMLSeq<Node> {
  const list = map.get(key, true)
  if (!isSeq<Node>(list) || list.anchor) throw new Error(SHARED)
  return list
}

// Turns "source: 0" into a "sources" list, in the same place and in the style of "destinations".
function sourceToList(map: YAMLMap) {
  map.delete('sources') // an empty "sources:" would clash with the new list
  const pair = map.items.find((item) => isScalar(item.key) && item.key.value === 'source')
  if (!pair || !isScalar(pair.key) || !isScalar(pair.value) || pair.value.anchor) throw new Error(SHARED)
  const list = new YAMLSeq<Node>()
  list.flow = getList(map, 'destinations').flow
  list.items.push(pair.value)
  if (list.flow) {
    list.comment = pair.value.comment
    pair.value.comment = null
  }
  pair.key.value = 'sources'
  pair.value = list
}

export function addEndpoint(text: string, edgeId: string, side: Side, nodeId: string): string {
  const doc = parseYaml(text)
  const { edge, map } = findEdge(doc, text, edgeId)
  const current = side === 'source' ? edge.sources : edge.destinations
  if (current.includes(nodeId)) throw new Error(`Node ${nodeId} is already a ${side} of ${edge.label}.`)

  if (side === 'source' && (map.get('sources') ?? null) === null) sourceToList(map)
  getList(map, `${side}s`).items.push(new Scalar(BigInt(nodeId)))

  return checked(writeYaml(doc, text))
}

export function removeEndpoint(text: string, edgeId: string, side: Side, nodeId: string): string {
  const doc = parseYaml(text)
  const { edge, map } = findEdge(doc, text, edgeId)
  const current = side === 'source' ? edge.sources : edge.destinations
  if (current.length === 1) throw new Error(`${edge.label} needs at least one ${side}, so node ${nodeId} cannot be removed.`)

  const list = getList(map, `${side}s`)
  const [removed] = list.items.splice(current.indexOf(nodeId), 1)
  keepCommentAbove(list, removed, current.indexOf(nodeId))

  return checked(writeYaml(doc, text))
}

// A comment on its own line above the removed entry moves to the entry that takes its place.
function keepCommentAbove(list: YAMLSeq<Node>, removed: Node, index: number) {
  if (!removed.commentBefore) return
  const next = list.items[index]
  if (next) next.commentBefore = [removed.commentBefore, next.commentBefore].filter(Boolean).join('\n')
  else list.comment = [removed.commentBefore, list.comment].filter(Boolean).join('\n')
}

// Reads the result again, so an edit that breaks any rule is refused.
function checked(text: string): string {
  readWorkflow(text)
  return text
}
