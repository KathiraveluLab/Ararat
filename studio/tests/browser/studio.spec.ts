import { mkdirSync, readFileSync } from 'node:fs'
import { expect, test as base, type Page } from '@playwright/test'

// tests/verify_exports.py reads the files saved here. Playwright clears test-results before each run.
const downloads = 'test-results/downloads/'
const fixture = (name: string) => `tests/fixtures/${name}.yaml`
const variants = ['reference', 'crlf', 'unicode', 'unicode_crlf', 'bom', 'no_final_lf']

// Every test fails on a console error, an uncaught exception or a request that leaves the local server.
const test = base.extend<{ page: Page }>({
  page: async ({ page, baseURL }, use) => {
    const problems: string[] = []
    page.on('console', m => { if (['error', 'warning'].includes(m.type())) problems.push(m.text()) })
    page.on('pageerror', error => problems.push(String(error)))
    page.on('request', r => { if (!r.url().startsWith(baseURL!) && !r.url().startsWith('blob:')) problems.push(r.url()) })
    await page.goto('/')
    await expect(page.locator('.react-flow__edge')).toHaveCount(8)
    await use(page)
    expect(problems).toEqual([])
  },
})

const node = (page: Page, id: string) => page.locator(`.react-flow__node[data-id="${id}"]`)
const link = (page: Page, id: string) => page.locator(`.react-flow__edge[data-id="${id}"]`)
const members = (page: Page, side: 'Sources' | 'Destinations') =>
  page.getByRole('region', { name: side }).locator('li .service-id')
const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true })

async function open(page: Page, name: string) {
  await page.getByLabel('Workflow file').setInputFiles(fixture(name))
  await expect(page.locator('.file span')).toHaveText(name + '.yaml')
}

async function save(page: Page, name: string, control = 'Export YAML') {
  mkdirSync(downloads, { recursive: true })
  const [download] = await Promise.all([page.waitForEvent('download'), button(page, control).click()])
  const path = downloads + name + '.yaml'
  await download.saveAs(path)
  return { path, filename: download.suggestedFilename(), bytes: readFileSync(path) }
}

async function drag(page: Page, from: [string, string], to: [string, string]) {
  const [a, b] = await Promise.all([from, to].map(([id, port]) => node(page, id).locator('.port.' + port).boundingBox()))
  await page.mouse.move(a!.x + a!.width / 2, a!.y + a!.height / 2)
  await page.mouse.down()
  await page.mouse.move(b!.x, b!.y, { steps: 8 })
  await page.mouse.move(b!.x + b!.width / 2, b!.y + b!.height / 2, { steps: 3 })
  await page.mouse.up()
}

async function moveCard(page: Page, id: string) {
  const before = (await node(page, id).boundingBox())!
  await page.mouse.move(before.x + 100, before.y + 8)
  await page.mouse.down()
  await page.mouse.move(before.x + 130, before.y - 40, { steps: 5 })
  await page.mouse.up()
  expect((await node(page, id).boundingBox())!.y).toBeLessThan(before.y - 20)
}

test('renders the reference workflow from its YAML', async ({ page }) => {
  for (const [id, name] of [
    ['0', 'Primary Optical Sensor'], ['1', 'Primary Radar Sensor'], ['2', 'Backup Thermal Sensor'],
    ['3', 'Backup Acoustic Sensor'], ['4', 'Hazard Fusion Engine'], ['5', 'Alert Broadcaster'],
  ]) {
    await expect(node(page, 'node:' + id).locator('.service-id')).toHaveText(id)
    await expect(node(page, 'node:' + id).locator('.service-name')).toHaveText(name)
    await expect(node(page, 'node:' + id).locator('.badge')).toHaveCount(id === '4' || id === '5' ? 1 : 0)
  }
  await expect(page.locator('.react-flow__node-service')).toHaveCount(6)
  await expect(page.locator('.react-flow__node-junction')).toHaveCount(2)
  await expect(page.locator('.junction-label')).toHaveText(['PRIMARY_COHORT_FUSION', 'BACKUP_COHORT_FUSION'])
  for (const [edge, sources, destinations] of [['1', ['0', '1'], ['4', '5']], ['2', ['2', '3'], ['4', '5']]] as const) {
    await node(page, 'edge:' + edge).click()
    await expect(members(page, 'Sources')).toHaveText([...sources])
    await expect(members(page, 'Destinations')).toHaveText([...destinations])
  }

  // All cards and junctions fit inside the canvas, and none overlap.
  const canvas = (await page.getByRole('main').boundingBox())!
  const boxes = await Promise.all((await page.locator('.react-flow__node').all()).map(async n => (await n.boundingBox())!))
  for (const [i, a] of boxes.entries()) {
    expect(a.x >= canvas.x && a.y >= canvas.y && a.x + a.width <= canvas.x + canvas.width && a.y + a.height <= canvas.y + canvas.height).toBe(true)
    for (const b of boxes.slice(i + 1)) {
      expect(a.x + a.width <= b.x || b.x + b.width <= a.x || a.y + a.height <= b.y || b.y + b.height <= a.y).toBe(true)
    }
  }
})

test('adds a source and a destination by dragging, then exports and reimports', async ({ page }, info) => {
  await page.screenshot({ path: info.outputPath('before.png') })
  await drag(page, ['node:2', 'output'], ['edge:1', 'input'])
  await expect(link(page, 'edge:1/source/node:2')).toHaveCount(1)
  await drag(page, ['edge:1', 'output'], ['node:3', 'input'])
  await expect(link(page, 'edge:1/destination/node:3')).toHaveCount(1)
  await expect(members(page, 'Sources')).toHaveText(['0', '1', '2'])
  await expect(members(page, 'Destinations')).toHaveText(['4', '5', '3'])
  await expect(page.locator('.changes li')).toHaveCount(2)
  await page.screenshot({ path: info.outputPath('after.png') })

  const { path, filename } = await save(page, 'reference.canvas')
  expect(filename).toBe('multisource_fusion.edited.yaml')
  await button(page, 'Undo').click()
  await button(page, 'Undo').click()
  await expect(page.locator('.react-flow__edge')).toHaveCount(8)

  await page.getByLabel('Workflow file').setInputFiles(path)
  await expect(page.locator('.react-flow__edge')).toHaveCount(10)
  await expect(page.locator('.react-flow__node')).toHaveCount(8)
  await expect(members(page, 'Sources')).toHaveText(['0', '1', '2'])
  await expect(members(page, 'Destinations')).toHaveText(['4', '5', '3'])
})

for (const [title, from, to, reason] of [
  ['a duplicate source', ['node:0', 'output'], ['edge:1', 'input'], 'Duplicate member'],
  ['a duplicate destination', ['edge:2', 'output'], ['node:4', 'input'], 'Duplicate member'],
  ['a service on both sides', ['node:4', 'output'], ['edge:1', 'input'], 'Self-dependency'],
  ['a direct service link', ['node:0', 'output'], ['node:4', 'input'], 'hyperedge junction'],
  ['a junction-to-junction link', ['edge:1', 'output'], ['edge:2', 'input'], 'only to services'],
  ['a reversed connection', ['node:2', 'input'], ['edge:1', 'input'], 'Wrong direction'],
] as [string, [string, string], [string, string], string][]) {
  test(`rejects ${title} without changing the document`, async ({ page }) => {
    await drag(page, from, to)
    await expect(page.getByRole('alert')).toContainText(reason)
    await expect(page.locator('.react-flow__edge')).toHaveCount(8)
    await expect(button(page, 'Undo')).toBeDisabled()
    await expect(page.locator('.changes li')).toHaveCount(0)
  })
}

for (const name of variants) {
  test(`preserves ${name} through no-op, undo and three edits`, async ({ page }) => {
    const original = readFileSync(fixture(name))
    await open(page, name)
    await moveCard(page, 'node:0')
    const noop = await save(page, name + '.noop')
    expect(noop.filename).toBe(name + '.yaml')
    expect(noop.bytes.equals(original)).toBe(true)

    // Moving a card selects it, so return to the hyperedge before editing.
    await node(page, 'edge:1').click()
    const sources = page.getByRole('region', { name: 'Sources' })
    await sources.getByRole('combobox').selectOption('node:2')
    await button(page, 'Add source').click()
    await expect(members(page, 'Sources')).toHaveText(['0', '1', '2'])
    await save(page, name + '.add')
    await page.keyboard.press('Control+z')
    await expect(page.locator('.changes li')).toHaveCount(0)
    expect((await save(page, name + '.reverted')).bytes.equals(original)).toBe(true)

    await button(page, 'Remove destination 5').click()
    await expect(link(page, 'edge:1/destination/node:5')).toHaveCount(0)
    await expect(button(page, 'Remove destination 4')).toBeDisabled()
    await save(page, name + '.remove')
    await button(page, 'Undo').click()

    await node(page, 'edge:2').click()
    await button(page, 'Replace source 3').click()
    await sources.getByRole('combobox').selectOption('node:1')
    await button(page, 'Replace source').click()
    await expect(members(page, 'Sources')).toHaveText(['2', '1'])
    const { path } = await save(page, name + '.replace')
    await button(page, 'Undo').click()
    await page.getByLabel('Workflow file').setInputFiles(path)
    await node(page, 'edge:2').click()
    await expect(members(page, 'Sources')).toHaveText(['2', '1'])
  })
}

test('keeps the session when a file is rejected or the user declines to discard edits', async ({ page }) => {
  await drag(page, ['node:2', 'output'], ['edge:1', 'input'])
  await expect(page.locator('.react-flow__edge')).toHaveCount(9)
  page.once('dialog', dialog => dialog.dismiss())
  await page.getByLabel('Workflow file').setInputFiles(fixture('crlf'))
  await expect(page.locator('.file span')).toHaveText('multisource_fusion.yaml')
  page.once('dialog', dialog => dialog.accept())
  await page.getByLabel('Workflow file').setInputFiles(fixture('rejected-label'))
  await expect(page.getByRole('alert')).toContainText('rejected-label.yaml was not opened')
  await expect(page.locator('.react-flow__edge')).toHaveCount(9)
  page.once('dialog', dialog => dialog.accept())
  await button(page, 'Reset to reference').click()
  await expect(page.locator('.react-flow__edge')).toHaveCount(8)
})

test('opens an unsupported workflow read-only and returns its original bytes', async ({ page }) => {
  await open(page, 'optional')
  await expect(page.getByText('Read-only workflow')).toBeVisible()
  await expect(page.getByRole('combobox')).toHaveCount(0)
  await expect(page.locator('.port.connectable')).toHaveCount(0)
  const { bytes } = await save(page, 'optional.noop', 'Download original')
  expect(bytes.equals(readFileSync(fixture('optional')))).toBe(true)
})

test('edits, undoes and exports with the keyboard alone', async ({ page }) => {
  async function tabTo(target: ReturnType<typeof button>) {
    for (let i = 0; i < 40; i++) {
      if (await target.evaluate(e => e === document.activeElement)) return
      await page.keyboard.press('Tab')
    }
    throw new Error('Control is not reachable with Tab')
  }
  await tabTo(node(page, 'edge:2'))
  await page.keyboard.press('Enter')
  await expect(page.getByRole('heading', { name: 'Hyperedge 2' })).toBeVisible()
  const chooser = page.getByRole('region', { name: 'Sources' }).getByRole('combobox')
  await tabTo(chooser)
  await page.keyboard.press('0')
  await expect(chooser).toHaveValue('node:0')
  await tabTo(button(page, 'Add source'))
  await page.keyboard.press('Enter')
  await expect(members(page, 'Sources')).toHaveText(['2', '3', '0'])
  await expect(chooser).toBeFocused()
  await page.keyboard.press('Control+z')
  await expect(members(page, 'Sources')).toHaveText(['2', '3'])
  await tabTo(button(page, 'Export YAML'))
  const [download] = await Promise.all([page.waitForEvent('download'), page.keyboard.press('Enter')])
  expect(download.suggestedFilename()).toBe('multisource_fusion.yaml')
})
