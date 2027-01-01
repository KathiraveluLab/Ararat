export type Entry = Record<string, unknown>

export function check(ok: boolean, message: string): asserts ok {
  if (!ok) throw new Error(message)
}

export function isMapping(value: unknown): value is Entry {
  return typeof value === 'object' && value !== null && !Array.isArray(value) && !(value instanceof Date)
}

export function readId(value: unknown, what: string): string {
  const text = typeof value === 'bigint' || typeof value === 'string' ? String(value).trim() : ''
  check(/^[-+]?\d+$/.test(text), `${what} must be a whole number.`)
  const id = BigInt(text.replace('+', ''))
  check(BigInt.asIntN(64, id) === id, `${what} is too large.`)
  return String(id)
}
