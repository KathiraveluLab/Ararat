import { describe, expect, it } from 'vitest'
import { findBlocked } from '../src/workflow/failures'
import { findLoopEdges } from '../src/workflow/loops'
import { readWorkflow } from '../src/workflow/read'
import type { Hyperedge } from '../src/workflow/types'
import { fusion, load } from './files'

const edge = (id: string, sources: string[], destinations: string[], feedback?: boolean): Hyperedge => ({
  id, label: `E${id}`, sources, destinations, blocking: true, feedback,
})

describe('findLoopEdges', () => {
  it('finds the edge that closes the loop of each cyclic workflow', () => {
    expect([...findLoopEdges(readWorkflow(load('neuromodulation.yaml')).hyperedges)]).toEqual(['4'])
    expect([...findLoopEdges(readWorkflow(load('carbon_aware_eo.yaml')).hyperedges)]).toEqual(['6'])
    expect([...findLoopEdges(readWorkflow(fusion).hyperedges)]).toEqual([])
  })

  it('uses is_feedback when the file sets it', () => {
    expect([...findLoopEdges([edge('1', ['0'], ['1'], true), edge('2', ['1'], ['0'])])]).toEqual(['1'])
    expect([...findLoopEdges([edge('1', ['0'], ['1']), edge('2', ['1'], ['0'], false)])]).toEqual(['1'])
  })
})

describe('findBlocked', () => {
  const blocked = (text: string, ...failed: string[]) => {
    const workflow = readWorkflow(text)
    return [...findBlocked(workflow, new Set(failed), findLoopEdges(workflow.hyperedges))].sort()
  }

  it('lets the backup sensors take over at an ANY node', () => {
    expect(blocked(fusion, '0')).toEqual([])
    expect(blocked(fusion, '0', '1')).toEqual([])
    expect(blocked(fusion, '0', '2')).toEqual(['4', '5'])
  })

  it('blocks an ALL node after one failed source', () => {
    const allNodes = fusion.replaceAll('join_mode: ANY', 'join_mode: ALL')
    expect(blocked(allNodes, '0')).toEqual(['4', '5'])
  })

  it('passes the block on, but not through the loop edge', () => {
    expect(blocked(load('neuromodulation.yaml'), '1')).toEqual(['2', '3'])
    expect(blocked(load('carbon_aware_eo.yaml'), '1')).toEqual(['4', '5'])
  })
})
