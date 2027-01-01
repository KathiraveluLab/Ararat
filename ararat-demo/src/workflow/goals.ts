import { check, isMapping, readId } from './check'
import type { Entry } from './check'
import type { Hyperedge, Service } from './types'

const LIMITS = ['at_least', 'at_most', 'settles_within']
const KEYS = ['node', 'field', 'equals', ...LIMITS]

// The json_fields type of a value, or undefined if a goal cannot compare it.
function typeOf(value: unknown): string | undefined {
  if (typeof value === 'bigint' || typeof value === 'number') return Number.isFinite(Number(value)) ? 'number' : undefined
  return typeof value === 'string' || typeof value === 'boolean' ? typeof value : undefined
}

// Checks "until" by itself, for example {field: error, at_most: 0.01}.
function checkUntil(until: unknown, label: string): asserts until is Entry {
  check(isMapping(until), `${label}: until must be a mapping such as {field: error, at_most: 0.01}.`)
  const unknownKey = Object.keys(until).find((key) => !KEYS.includes(key))
  check(unknownKey === undefined, `${label}: until has an unknown key "${unknownKey}".`)
  check(typeof until.field === 'string' && until.field !== '', `${label}: until must name an output field in "field".`)

  const limits = LIMITS.filter((key) => key in until)
  const hasEquals = 'equals' in until
  check(hasEquals !== limits.length > 0, `${label}: until needs either equals or a limit such as at_most.`)
  check(!hasEquals || typeOf(until.equals) !== undefined, `${label}: equals must be a number, text or true/false.`)
  for (const key of limits) check(typeOf(until[key]) === 'number', `${label}: ${key} must be a number.`)

  const { at_least, at_most, settles_within = 0 } = until as Record<string, number | undefined>
  check(at_least === undefined || at_most === undefined || at_least <= at_most, `${label}: at_least is above at_most.`)
  check(settles_within >= 0, `${label}: settles_within is below 0.`)
}

// "until" and "max_rounds" say when a loop ends, so they must fit the connections.
// Follows check_loop_goals in Ararat's scripts/northbound_api.py.
export function checkLoopGoal(entry: Entry, edge: Hyperedge, closesLoop: boolean, services: Service[]) {
  const { label, sources } = edge
  const until = entry.until ?? null
  const rounds = entry.max_rounds ?? null
  if (until === null && rounds === null) return

  const roundsOk = rounds === null || (typeof rounds === 'bigint' && rounds >= 1n && BigInt.asIntN(64, rounds) === rounds)
  check(roundsOk, `${label}: max_rounds must be a whole number of at least 1.`)
  check(closesLoop, `${label} sets until or max_rounds, so it must be the hyperedge that closes a loop.`)
  if (until === null) return

  checkUntil(until, label)
  const hasNode = 'node' in until
  check(hasNode || sources.length === 1, `${label} can have only one source, because its until does not say which "node" to check.`)
  const nodeId = hasNode ? readId(until.node, `${label}: node in until`) : sources[0]
  check(sources.includes(nodeId), `${label}: until checks node ${nodeId}, so that node must be a source.`)

  const declared = services.find((service) => service.id === nodeId)!.jsonFields[until.field as string]
  const expected = 'equals' in until ? typeOf(until.equals) : 'number'
  check(declared !== undefined, `${label}: until checks "${until.field}", but node ${nodeId} does not have it in json_fields.`)
  check(declared === expected, `${label}: until compares "${until.field}" with a ${expected}, but it is a ${declared}.`)
}
