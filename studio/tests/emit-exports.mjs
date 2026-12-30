import { writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { runnerImport } from 'vite'

// Load the same TypeScript modules as the unit tests without starting a server.
const { module } = await runnerImport('./tests/unit/fixtures.ts')
const { variants, load, edits, text, fromText } = module
const save = (name, session) => writeFileSync(join(process.argv[2], name + '.yaml'), session.exportBytes())
for (const name of variants) {
  const session = load(name)
  save(name + '.noop', session)
  session.edit(edits[0])
  session.undo()
  save(name + '.reverted', session)
  for (const edit of edits) {
    const changed = load(name)
    changed.edit(edit)
    save(name + '.' + edit.kind, changed)
  }
}
const ids = fromText(text('ids').replace('source: "007"', 'sources: ["007"]'))
ids.edit({ ...edits[0], edge: 'edge:9223372036854775807', service: 'node:7' })
save('ids.add', ids)
save('settings.noop', load('settings'))
save('optional.noop', load('optional'))
