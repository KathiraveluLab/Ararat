// The files in workflows/ are copies of the ones in the Ararat repository.
const files = import.meta.glob<string>('../workflows/*.yaml', { query: '?raw', import: 'default', eager: true })

export const samples = Object.entries(files).map(([path, text]) => ({ name: path.split('/').pop()!, text }))
