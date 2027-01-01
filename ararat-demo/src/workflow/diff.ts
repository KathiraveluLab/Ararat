import type { Workflow } from './types'

export interface ChangedLine {
  kind: 'removed' | 'added'
  line: number // in the original file for removed lines, in the new file for added lines
  text: string
}

// common[i][j] is the number of lines that before[i..] and after[j..] can share, in order.
function countCommon(before: string[], after: string[]): number[][] {
  const common = Array.from({ length: before.length + 1 }, () => Array<number>(after.length + 1).fill(0))
  for (let i = before.length - 1; i >= 0; i--) {
    for (let j = after.length - 1; j >= 0; j--) {
      common[i][j] =
        before[i] === after[j] ? common[i + 1][j + 1] + 1 : Math.max(common[i + 1][j], common[i][j + 1])
    }
  }
  return common
}

export function changedLines(beforeText: string, afterText: string): ChangedLine[] {
  const before = beforeText.split(/\r?\n/)
  const after = afterText.split(/\r?\n/)
  const common = countCommon(before, after)
  const changes: ChangedLine[] = []
  let i = 0
  let j = 0
  while (i < before.length || j < after.length) {
    if (i < before.length && j < after.length && before[i] === after[j]) {
      i++
      j++
    } else if (j === after.length || (i < before.length && common[i + 1][j] >= common[i][j + 1])) {
      changes.push({ kind: 'removed', line: i + 1, text: before[i] })
      i++
    } else {
      changes.push({ kind: 'added', line: j + 1, text: after[j] })
      j++
    }
  }
  return changes
}

// Names each connection that was added or removed, for example "PRIMARY: added source 2".
export function changedConnections(before: Workflow, after: Workflow): string[] {
  return before.hyperedges.flatMap((old, index) => {
    const now = after.hyperedges[index]
    const compare = (side: string, oldIds: string[], newIds: string[]) => [
      ...newIds.filter((id) => !oldIds.includes(id)).map((id) => `${old.label}: added ${side} ${id}`),
      ...oldIds.filter((id) => !newIds.includes(id)).map((id) => `${old.label}: removed ${side} ${id}`),
    ]
    return [
      ...compare('source', old.sources, now.sources),
      ...compare('destination', old.destinations, now.destinations),
    ]
  })
}
