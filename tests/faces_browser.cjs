// Face grouping in the page: the loop and the owner grid play smiles in the server's (interleaved)
// order, "Group by person" appears only when the server sends person ids (managers only) and puts
// each person's smiles together with a "person N" label, the about card says smiles are grouped by
// face, and a device that joined under the older wording sees the card once more.
// Self-contained: the page is served from this checkout and the box server is a stub.
// usage: NODE_PATH=<dir with playwright>/node_modules node tests/faces_browser.cjs [shot.png]
const { chromium } = require('playwright')
const fs = require('fs')
const path = require('path')
const ROOT = path.resolve(__dirname, '..')
const ORIGIN = 'https://smilebox.test'
const API = 'https://idvorkin--smilebox.us-east.modal.run'
const BOX = 'AbCdEfGhIjKlMnOp'
const JOIN = 'join-key-xyz'
const OWNER_KEY = 'owner-key-xyz'
const SHOT = process.argv[2] || ''
let failures = 0
const check = (ok, msg) => {
  console.log((ok ? 'PASS ' : 'FAIL ') + msg)
  if (!ok) failures++
}

// The server's interleaved order: p1, p2, p1, p2, p1 (not newest first). Ids say who is who.
const SMILES = [
  { id: '1800000000005-aaaa05', person: 'p1' },
  { id: '1800000000004-bbbb04', person: 'p2' },
  { id: '1800000000003-aaaa03', person: 'p1' },
  { id: '1800000000002-bbbb02', person: 'p2' },
  { id: '1800000000001-aaaa01', person: 'p1' },
]
const ORDER = SMILES.map(s => s.id)

// A tiny solid JPEG per smile (no faces needed: the server does the grouping).
async function images(browser) {
  const page = await browser.newPage()
  const out = await page.evaluate(n => {
    return Array.from({ length: n }, (_, i) => {
      const c = document.createElement('canvas')
      c.width = c.height = 120
      const g = c.getContext('2d')
      g.fillStyle = `hsl(${i * 70}, 70%, 55%)`
      g.fillRect(0, 0, 120, 120)
      return c.toDataURL('image/jpeg').split(',')[1]
    })
  }, SMILES.length)
  await page.close()
  return out.map(b => Buffer.from(b, 'base64'))
}

function stubServer(jpegs) {
  return route => {
    const req = route.request()
    const url = new URL(req.url())
    const key = req.headers()['x-box-key'] || ''
    const cors = { 'Access-Control-Allow-Origin': '*' }
    const json = (body, status = 200) => route.fulfill({ status, contentType: 'application/json', headers: cors, body: JSON.stringify(body) })
    if (req.method() === 'OPTIONS') return route.fulfill({ status: 204, headers: { ...cors, 'Access-Control-Allow-Headers': '*', 'Access-Control-Allow-Methods': '*' } })
    const role = key === OWNER_KEY ? 'owner' : key === JOIN ? 'member' : null
    if (!role) return json({ error: 'no such box, or wrong key' }, 403)
    const base = `/boxes/${BOX}/smiles`
    if (url.pathname === base) {
      return json({
        role,
        // As the server does: person ids for managers only.
        smiles: SMILES.map(s => ({ id: s.id, created: 1800000000, ...(role === 'owner' ? { person: s.person } : {}) })),
        max_smiles: 100,
        hard_max_smiles: 500,
        when_full: 'reject',
        expires: null,
        ...(role === 'owner' ? { managers: [] } : {}),
      })
    }
    const i = SMILES.findIndex(s => url.pathname === `${base}/${s.id}`)
    if (i >= 0) return route.fulfill({ contentType: 'image/jpeg', headers: cors, body: jpegs[i] })
    return json({ error: 'not stubbed' }, 404)
  }
}

async function open(browser, url, handler, storage = {}) {
  const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, deviceScaleFactor: 2 })
  await ctx.addInitScript(storage => {
    if (sessionStorage.getItem('__seeded')) return
    sessionStorage.setItem('__seeded', '1')
    for (const [k, v] of Object.entries(storage)) localStorage.setItem(k, v)
  }, storage)
  const page = await ctx.newPage()
  page.on('dialog', d => {
    check(false, `unexpected dialog: ${d.message()}`)
    d.dismiss()
  })
  page.on('pageerror', e => check(false, `page error: ${e.message}`))
  await page.route(`${ORIGIN}/**`, route => {
    const p = new URL(route.request().url()).pathname
    if (p === '/' || p === '/index.html') return route.fulfill({ contentType: 'text/html', path: path.join(ROOT, 'index.html') })
    const file = path.join(ROOT, p)
    if (file.startsWith(ROOT) && fs.existsSync(file)) return route.fulfill({ path: file })
    return route.fulfill({ status: 404, body: '' })
  })
  await page.route(`${API}/**`, handler)
  await page.route(/googleapis|github\.com|jsdelivr|fonts\.|umami/, route => route.abort())
  await page.goto(url)
  return { page, ctx }
}

const tileIds = page => page.$$eval('#admin-grid .sb-tile', tiles => tiles.map(t => t.dataset.id))
const tileLabels = page =>
  page.$$eval('#admin-grid .sb-tile', tiles => tiles.map(t => (t.querySelector('.sb-person:not([hidden])') || {}).textContent || ''))

;(async () => {
  const browser = await chromium.launch()
  const handler = stubServer(await images(browser))

  {
    // The owner: the loop and the grid follow the server's order; grouping is a toggle.
    const { page, ctx } = await open(browser, `${ORIGIN}/?box=${BOX}#k=${JOIN}&owner=${OWNER_KEY}`, handler)
    await page.waitForFunction(() => share && share.role === 'owner' && share.smiles.length === 5)
    await page.evaluate(() => clearInterval(loopTimer))
    const loop = await page.evaluate(() => playlist().map(s => s.id))
    check(JSON.stringify(loop) === JSON.stringify(ORDER), 'loop: plays in the server order (people alternate)')
    await page.waitForFunction(() => document.querySelectorAll('#admin-grid .sb-tile img[src^="blob:"]').length === 5)
    check(JSON.stringify(await tileIds(page)) === JSON.stringify(ORDER), 'grid: tiles in the server order')
    check(await page.isVisible('#admin-group-wrap'), 'grid: "Group by person" offered when the server sends person ids')
    check((await tileLabels(page)).every(l => l === ''), 'grid: no person labels until grouped')
    await page.check('#admin-group')
    const grouped = await tileIds(page)
    const want = [...SMILES.filter(s => s.person === 'p1'), ...SMILES.filter(s => s.person === 'p2')].map(s => s.id)
    check(JSON.stringify(grouped) === JSON.stringify(want), 'grouped: person 1 first, then person 2, each in server order')
    const labels = await tileLabels(page)
    check(JSON.stringify(labels) === JSON.stringify(['person 1', 'person 1', 'person 1', 'person 2', 'person 2']), `grouped: labels (${labels.join('|')})`)
    check((await page.evaluate(() => localStorage.getItem('smilebox.groupByPerson'))) === 'true', 'grouped: remembered on this device')
    if (SHOT) {
      await page.locator('#admin-grid').scrollIntoViewIfNeeded()
      await page.locator('#smile-admin').screenshot({ path: SHOT })
    }
    await page.uncheck('#admin-group')
    check(JSON.stringify(await tileIds(page)) === JSON.stringify(ORDER), 'ungrouped: back to the server order')
    check((await page.evaluate(() => localStorage.getItem('smilebox.groupByPerson'))) === null, 'ungrouped: preference cleared')
    await ctx.close()
  }

  {
    // A member: same loop order, no person ids, no grid.
    const joined = JSON.stringify({ [BOX]: { join: JOIN, joined: true, consent: 3 } })
    const { page, ctx } = await open(browser, `${ORIGIN}/?box=${BOX}`, handler, { 'smilebox.boxes': joined })
    await page.waitForFunction(() => share && share.role === 'member' && share.smiles.length === 5)
    const loop = await page.evaluate(() => playlist().map(s => s.id))
    check(JSON.stringify(loop) === JSON.stringify(ORDER), 'member: loop in the server order')
    check(await page.evaluate(() => share.smiles.every(s => !s.person)), 'member: no person ids')
    check(await page.isHidden('#smile-admin'), 'member: no owner grid')
    await ctx.close()
  }

  {
    // A device that joined under the flag wording (consent 2) sees the card once more, with the new line.
    const old = JSON.stringify({ [BOX]: { join: JOIN, joined: true, consent: 2 } })
    const { page, ctx } = await open(browser, `${ORIGIN}/?box=${BOX}`, handler, { 'smilebox.boxes': old })
    await page.waitForTimeout(800)
    check(await page.isVisible('#smile-about'), 'joined before grouping: the about card shows again')
    const line = await page.textContent('#about-faces')
    check(line === 'Smilebox groups smiles by face so the slideshow mixes people. It never names anyone.', 'about card: the grouping line')
    check(await page.isVisible('#about-faces'), 'about card: the grouping line is visible')
    await page.click('#join-btn')
    const stored = await page.evaluate(() => JSON.parse(localStorage.getItem('smilebox.boxes')))
    check(stored[BOX].consent === 3, 'after Join: this device has seen the grouping wording')
    const foot = await page.textContent('footer')
    check(foot.includes('groups its smiles by face') && !foot.includes('not on a server'), 'footer: says the server groups by face')
    await ctx.close()
  }

  await browser.close()
  console.log(failures ? `${failures} FAILED` : 'all passed')
  process.exit(failures ? 1 : 0)
})().catch(e => {
  console.error(e)
  process.exit(1)
})
