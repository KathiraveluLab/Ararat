// The first text is the opened file and the last one is what the canvas shows.
export type History = string[]

export const currentText = (history: History) => history[history.length - 1]
export const canUndo = (history: History) => history.length > 1
export const addStep = (history: History, text: string): History => [...history, text]
export const undoStep = (history: History): History => (canUndo(history) ? history.slice(0, -1) : history)
