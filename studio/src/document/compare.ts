// Keep maps ordered and integers exact. JSON stringify would lose both distinctions.
export type Value = string | number | bigint | boolean | null | Value[] | Fields
export type Fields = Map<string, Value>

export function difference(a: Value, b: Value, path = 'workflow'): string | undefined {
  if (Object.is(a, b)) return
  if (Array.isArray(a) && Array.isArray(b)) {
    if (a.length !== b.length) return path
    for (let i = 0; i < a.length; i++) {
      const changed = difference(a[i], b[i], `${path}[${i}]`)
      if (changed) return changed
    }
    return
  }
  if (a instanceof Map && b instanceof Map) {
    const right = [...b]
    if (a.size !== right.length) return path
    let i = 0
    for (const [key, value] of a) {
      const [otherKey, otherValue] = right[i++]
      if (key !== otherKey) return `${path}.${key}`
      const changed = difference(value, otherValue, `${path}.${key}`)
      if (changed) return changed
    }
    return
  }
  return path
}

export function requireMatch(expected: Value, actual: Value) {
  const path = difference(expected, actual)
  if (path) throw new Error(`Unexpected change at ${path}`)
}

export type Side = 'sources' | 'destinations'
export type EndpointChange = { edgeIndex: number; side: Side; values: Value[] }

// Reconstruct the permitted result independently of the YAML mutation.
export function expectedTree(original: Fields, changes: readonly EndpointChange[]): Fields {
  const expected = structuredClone(original)
  const edges = expected.get('edges') as Fields[]
  for (const { edgeIndex, side, values } of changes) {
    edges[edgeIndex].set(side, [...values])
  }
  return expected
}
