import { expect, it } from 'vitest'
import { addEndpoint } from '../src/workflow/edit'
import { addStep, canUndo, currentText, undoStep } from '../src/workflow/history'
import { load } from './files'

it('undoes one edit at a time, back to the exact opened text', () => {
  const opened = load('neuromodulation_closed_loop.yaml')
  const first = addEndpoint(opened, '1', 'destination', '2')
  const second = addEndpoint(first, '2', 'destination', '3')
  let history = addStep(addStep([opened], first), second)

  history = undoStep(history)
  expect(currentText(history)).toBe(first)
  history = undoStep(history)
  expect(currentText(history)).toBe(opened)
  expect(canUndo(history)).toBe(false)
  expect(undoStep(history)).toEqual([opened])
})
