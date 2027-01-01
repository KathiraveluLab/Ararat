import { check, isMapping, readId } from './check'
import { checkLoopGoal } from './goals'
import { findLoopEdges } from './loops'
import type { Hyperedge, Service, Workflow } from './types'
import { parseYaml } from './yaml'

const PLATFORMS = ['', 'local', 'docker', 'singularity', 'apptainer']
const POLICIES = ['LATENCY_FIRST', 'ENERGY_AWARE', 'CARBON_AWARE', 'COST_AWARE', 'BALANCED_GREEN']
const JSON_TYPES = ['number', 'string', 'boolean', 'array', 'object']

function readText(value: unknown, what: string): string {
  check(typeof value === 'string', `${what} must be text. Put quotes around words like on, no or 12:30.`)
  return value
}

function readList(value: unknown, what: string): string[] {
  check(Array.isArray(value) && value.length > 0, `${what} must be a list with at least one node.`)
  const ids = value.map((item) => readId(item, `Each entry of ${what}`))
  check(new Set(ids).size === ids.length, `${what} has the same node twice.`)
  return ids
}

function readService(entry: unknown, index: number): Service {
  check(isMapping(entry), `Node number ${index + 1} in the list must have fields such as id and name.`)
  const id = readId(entry.id, `The id of node number ${index + 1} in the list`)
  const what = `Node ${id}`
  const name = readText(entry.name, `${what}: name`)
  // These defaults are used only when a field is missing. An empty "platform:" is an error.
  const { join_mode = 'ALL', json_io = false, retry_on_worker_loss = false } = entry
  const { platform: platformValue = '', image: imageValue = '' } = entry
  const platform = readText(platformValue, `${what}: platform`)
  const image = readText(imageValue, `${what}: image`)
  const joinMode = readText(join_mode, `${what}: join_mode`).toUpperCase()

  check(joinMode === 'ALL' || joinMode === 'ANY', `${what}: join_mode must be ALL or ANY.`)
  check(PLATFORMS.includes(platform), `${what}: platform "${platform}" is not supported.`)
  check(!/[;&|`$()<>\n\r]/.test(image), `${what}: image has a character that Ararat does not allow.`)
  check(typeof retry_on_worker_loss === 'boolean', `${what}: retry_on_worker_loss must be true or false.`)
  check(typeof json_io === 'boolean', `${what}: json_io must be true or false.`)
  check(!json_io || (platform !== '' && image !== ''), `${what}: json_io needs a platform and an image.`)
  for (const field of ['json_input', 'json_fields']) {
    const value = entry[field] ?? null
    check(value === null || isMapping(value), `${what}: ${field} must be a mapping.`)
    check(value === null || json_io, `${what}: ${field} needs json_io: true.`)
  }
  if (isMapping(entry.json_fields)) {
    const types = Object.values(entry.json_fields)
    check(types.length > 0, `${what}: json_fields must not be empty.`)
    check(types.every((type) => JSON_TYPES.includes(type as string)), `${what}: json_fields has an unknown type.`)
  }
  return { id, name, platform, joinMode, jsonFields: isMapping(entry.json_fields) ? entry.json_fields : {} }
}

function readHyperedge(entry: unknown, index: number): Hyperedge {
  check(isMapping(entry), `Hyperedge number ${index + 1} in the list must have fields such as id and label.`)
  const id = readId(entry.id, `The id of hyperedge number ${index + 1} in the list`)
  const label = readText(entry.label, `Hyperedge ${id}: label`)
  const sources =
    (entry.sources ?? null) === null
      ? [readId(entry.source, `${label}: source`)]
      : readList(entry.sources, `${label}: sources`)
  const destinations = readList(entry.destinations, `${label}: destinations`)
  const { is_blocking = true } = entry
  const feedback = entry.is_feedback ?? undefined

  check([true, false, 1n, 0n].includes(is_blocking as boolean | bigint), `${label}: is_blocking must be true/false or 1/0.`)
  check(feedback === undefined || typeof feedback === 'boolean', `${label}: is_feedback must be true or false.`)
  return { id, label, sources, destinations, blocking: Boolean(is_blocking), feedback }
}

function checkUnique(items: { id: string }[], what: string) {
  const ids = items.map((item) => item.id)
  const repeated = ids.find((id, index) => ids.indexOf(id) !== index)
  check(repeated === undefined, `Two ${what} have the id ${repeated}.`)
}

// Follows the checks of Ararat's src/infra/parser.mojo, and throws an error in plain words.
export function readWorkflow(text: string): Workflow {
  const data: unknown = parseYaml(text).toJS()
  check(isMapping(data), 'A workflow file must have fields such as nodes and edges.')
  check(Array.isArray(data.nodes), 'The file needs a "nodes" list.')
  check(Array.isArray(data.edges), 'The file needs an "edges" list.')
  check(POLICIES.includes((data.placement_policy ?? 'LATENCY_FIRST') as string), 'The placement_policy is not supported.')

  const services = data.nodes.map(readService)
  const hyperedges = data.edges.map(readHyperedge)
  checkUnique(services, 'nodes')
  checkUnique(hyperedges, 'hyperedges')
  for (const edge of hyperedges) {
    for (const id of [...edge.sources, ...edge.destinations]) {
      check(services.some((service) => service.id === id), `${edge.label} points to node ${id}, which does not exist.`)
    }
  }
  const loopEdges = findLoopEdges(hyperedges) // throws if an is_feedback value cannot work
  data.edges.forEach((entry, index) => {
    const edge = hyperedges[index]
    checkLoopGoal(entry, edge, loopEdges.has(edge.id), services)
  })
  return { name: String(data.workflow_name ?? ''), services, hyperedges }
}
