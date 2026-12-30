import type { Fields, Value } from '../document/compare'
import { hasCycle, normalizeId, type Hyperedge, type NodeKey, type Service, type Workflow } from './workflow'

const policies = ['LATENCY_FIRST', 'ENERGY_AWARE', 'CARBON_AWARE', 'COST_AWARE', 'BALANCED_GREEN']
const platforms = ['', 'local', 'docker', 'singularity', 'apptainer']
const fieldTypes = ['number', 'string', 'boolean', 'array', 'object']

function mapping(value: Value | undefined, path: string): Fields {
  if (!(value instanceof Map)) throw new Error(path + ' must be a mapping')
  return value
}

function sequence(value: Value | undefined, path: string): Value[] {
  if (!Array.isArray(value)) throw new Error(path + ' must be a list')
  return value
}

function text(value: Value | undefined, path: string): string {
  if (typeof value !== 'string') throw new Error(path + ' must be a string')
  return value
}

function flag(row: Fields, key: string, path: string): boolean {
  const value = row.get(key)
  if (value === undefined) return false
  if (typeof value !== 'boolean') throw new Error(path + '.' + key + ' must be a boolean')
  return value
}

function checkKeys(row: Fields, known: string[], path: string, reasons: string[]) {
  for (const key of row.keys()) {
    if (!known.includes(key)) reasons.push('Unknown field ' + path + '.' + key)
  }
}

function service(row: Fields, path: string, reasons: string[]): Service {
  checkKeys(row, ['id', 'name', 'platform', 'image', 'join_mode', 'retry_on_worker_loss',
    'json_io', 'json_input', 'json_fields'], path, reasons)
  const id = normalizeId(row.get('id'), path + '.id')
  const name = text(row.get('name'), path + '.name')
  const platform = text(row.has('platform') ? row.get('platform') : '', path + '.platform')
  const image = text(row.has('image') ? row.get('image') : '', path + '.image')
  const joinMode = text(row.has('join_mode') ? row.get('join_mode') : 'ALL', path + '.join_mode').toUpperCase()
  if (joinMode !== 'ANY' && joinMode !== 'ALL') throw new Error(path + '.join_mode must be ANY or ALL')
  if (!platforms.includes(platform)) throw new Error(path + '.platform is unsupported')
  if (/[;&|`$()<>\n\r]/.test(image)) throw new Error(path + '.image contains a forbidden character')

  const jsonIO = flag(row, 'json_io', path)
  const input = row.get('json_input')
  const fields = row.get('json_fields')
  if (jsonIO && (!platform || !image)) throw new Error(path + ' needs platform and image for json_io')
  if (!jsonIO && (input != null || fields != null)) throw new Error(path + ' requires json_io for JSON settings')
  const jsonInput = input == null ? input : mapping(input, path + '.json_input')
  const jsonFields = fields == null ? fields : mapping(fields, path + '.json_fields')
  if (jsonFields) {
    if (!jsonFields.size) throw new Error(path + '.json_fields must be nonempty')
    for (const [name, type] of jsonFields) {
      const field = path + '.json_fields.' + name
      if (!fieldTypes.includes(text(type, field))) throw new Error(field + ' has an unsupported type')
    }
  }
  return {
    key: `node:${id}`, id, name, platform, image, joinMode, jsonIO, jsonInput, jsonFields,
    retryOnWorkerLoss: flag(row, 'retry_on_worker_loss', path),
  }
}

function endpoints(values: Value[], nodes: ReadonlyMap<NodeKey, Service>, path: string): NodeKey[] {
  if (!values.length) throw new Error(path + ' must be nonempty')
  const seen = new Set<NodeKey>()
  for (const [index, value] of values.entries()) {
    const key: NodeKey = `node:${normalizeId(value, path + '[' + index + ']')}`
    if (!nodes.has(key)) throw new Error(path + ' references unknown ' + key)
    if (seen.has(key)) throw new Error(path + ' contains duplicate ' + key)
    seen.add(key)
  }
  return [...seen]
}

function hyperedge(row: Fields, nodes: ReadonlyMap<NodeKey, Service>, path: string, reasons: string[]): Hyperedge {
  checkKeys(row, ['id', 'label', 'source', 'sources', 'destinations', 'is_blocking', 'is_feedback'], path, reasons)
  const id = normalizeId(row.get('id'), path + '.id')
  const label = text(row.get('label'), path + '.label')
  const list = row.get('sources')
  const legacy = row.get('source')
  if (list != null && legacy != null) throw new Error(path + ' has ambiguous source and sources')
  if (row.has('source')) reasons.push(path + ' uses legacy source')
  const sources = list == null && legacy != null ? [legacy] : sequence(list, path + '.sources')
  const blocking = row.get('is_blocking')
  if (blocking !== undefined && typeof blocking !== 'boolean' && blocking !== 0n && blocking !== 1n) {
    throw new Error(path + '.is_blocking must be true, false, 0 or 1')
  }
  const feedback = row.get('is_feedback')
  if (feedback != null && typeof feedback !== 'boolean') throw new Error(path + '.is_feedback must be boolean or null')
  if (feedback != null) reasons.push(path + ' has an explicit feedback override')
  return {
    key: `edge:${id}`, id, label, feedback, blocking: blocking === undefined || blocking === true || blocking === 1n,
    sources: endpoints(sources, nodes, path + '.sources'),
    destinations: endpoints(sequence(row.get('destinations'), path + '.destinations'), nodes, path + '.destinations'),
  }
}

function indexByKey<T extends { key: string }>(rows: T[]): Map<T['key'], T> {
  const result = new Map<T['key'], T>()
  for (const row of rows) {
    if (result.has(row.key)) throw new Error('Duplicate ID ' + row.key)
    result.set(row.key, row)
  }
  return result
}

export function project(tree: Fields, reasons: string[]): Workflow {
  checkKeys(tree, ['workflow_name', 'placement_policy', 'nodes', 'edges'], 'workflow', reasons)
  const name = tree.has('workflow_name') ? text(tree.get('workflow_name'), 'workflow_name') : undefined
  const policy = text(tree.get('placement_policy') ?? 'LATENCY_FIRST', 'placement_policy')
  if (!policies.includes(policy)) throw new Error('Unsupported placement_policy')
  const services = sequence(tree.get('nodes'), 'nodes').map((value, i) => {
    const path = 'nodes[' + i + ']'
    return service(mapping(value, path), path, reasons)
  })
  const serviceByKey = indexByKey(services)
  const edges = sequence(tree.get('edges'), 'edges').map((value, i) => {
    const path = 'edges[' + i + ']'
    return hyperedge(mapping(value, path), serviceByKey, path, reasons)
  })
  const workflow = { name, policy, services, edges, serviceByKey, edgeByKey: indexByKey(edges) }
  if (hasCycle(workflow)) reasons.push('Cyclic workflow')
  return workflow
}
