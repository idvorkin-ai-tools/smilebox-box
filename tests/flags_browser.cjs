// Country flags in the page: the flag on the looping smile and in the corner of each owner tile,
// none for a smile without a country (or from an older server), and nothing odd rendered from a bad
// code. Self-contained: the page is served from this checkout and the box server is a stub.
// usage: NODE_PATH=<dir with playwright>/node_modules node tests/flags_browser.cjs [shot-prefix]
//   with a prefix, writes <prefix>-box.png and <prefix>-tiles.png (390 px wide)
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

// Drawn smileys (no real faces), one colour per smile, as JPEG bytes.
async function smileys(browser, colours) {
  const page = await browser.newPage()
  const out = await page.evaluate(colours => {
    return colours.map(colour => {
      const c = document.createElement('canvas')
      c.width = c.height = 240
      const g = c.getContext('2d')
      g.fillStyle = colour
      g.fillRect(0, 0, 240, 240)
      g.fillStyle = '#ffc83d'
      g.beginPath()
      g.arc(120, 120, 80, 0, 2 * Math.PI)
      g.fill()
      g.fillStyle = '#221d33'
      g.beginPath()
      g.arc(92, 100, 10, 0, 2 * Math.PI)
      g.arc(148, 100, 10, 0, 2 * Math.PI)
      g.fill()
      g.strokeStyle = '#221d33'
      g.lineWidth = 10
      g.beginPath()
      g.arc(120, 120, 48, 0.15 * Math.PI, 0.85 * Math.PI)
      g.stroke()
      return c.toDataURL('image/jpeg').split(',')[1]
    })
  }, colours)
  await page.close()
  return out.map(b => Buffer.from(b, 'base64'))
}

// The smiles the stub box holds, newest first. `country` is whatever the server would send.
const SMILES = [
  { id: '1800000000004-aaaa04', country: 'GB' },
  { id: '1800000000003-aaaa03' }, // no country: an older smile, or a private address
  { id: '1800000000002-aaaa02', country: '<img src=x onerror=alert(1)>' },
  { id: '1800000000001-aaaa01', country: 'JP' },
]

function stubServer(images) {
  const handler = route => {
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
        smiles: SMILES.map(s => ({ id: s.id, created: 1800000000, ...(s.country ? { country: s.country } : {}) })),
        max_smiles: 100,
        hard_max_smiles: 500,
        when_full: 'reject',
        expires: null,
        ...(role === 'owner' ? { managers: [] } : {}),
      })
    }
    const i = SMILES.findIndex(s => url.pathname === `${base}/${s.id}`)
    if (i >= 0) return route.fulfill({ contentType: 'image/jpeg', headers: cors, body: images[i] })
    return json({ error: 'not stubbed' }, 404)
  }
  return { handler }
}

async function open(browser, url, server, storage = {}) {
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
  await page.route(`${API}/**`, server.handler)
  await page.route(/googleapis|github\.com|jsdelivr|fonts\.|umami/, route => route.abort())
  await page.goto(url)
  return { page, ctx }
}

;(async () => {
  const browser = await chromium.launch()
  const images = await smileys(browser, ['#3b6fd8', '#d84b3b', '#3bd88a', '#a03bd8'])
  const server = stubServer(images)

  {
    // The owner: the flag rides on the looping smile and sits in each tile's corner.
    const { page, ctx } = await open(browser, `${ORIGIN}/?box=${BOX}#k=${JOIN}&owner=${OWNER_KEY}`, server)
    await page.waitForFunction(() => share && share.role === 'owner' && shownKey === `box-1800000000004-aaaa04`)
    await page.evaluate(() => clearInterval(loopTimer)) // hold the loop still while we look
    check((await page.textContent('#smile-flag')) === '🇬🇧' && (await page.isVisible('#smile-flag')), 'box: a GB smile shows 🇬🇧')
    check((await page.getAttribute('#smile-flag', 'aria-label')) === 'Taken in GB', 'box: the flag has a spoken label')
    if (SHOT) {
      await page.waitForTimeout(700) // the cross-fade
      await page.locator('#smile-box').screenshot({ path: `${SHOT}-box.png` })
    }
    await page.evaluate(() => {
      loopPos = 1
      renderBox()
    })
    await page.waitForFunction(() => shownKey === 'box-1800000000003-aaaa03')
    check(await page.isHidden('#smile-flag'), 'box: a smile with no country shows no flag')
    await page.evaluate(() => {
      loopPos = 2
      renderBox()
    })
    await page.waitForFunction(() => shownKey === 'box-1800000000002-aaaa02')
    check(await page.isHidden('#smile-flag'), 'box: a malformed country shows no flag')
    check((await page.locator('#smile-box img[src="x"]').count()) === 0, 'box: a malformed country is never markup')

    await page.waitForFunction(() => document.querySelectorAll('#admin-grid .sb-tile img[src^="blob:"]').length === 4)
    const flags = await page.$$eval('#admin-grid .sb-tile', tiles => tiles.map(t => (t.querySelector('.sb-flag:not([hidden])') || {}).textContent || ''))
    check(JSON.stringify(flags) === JSON.stringify(['🇬🇧', '', '', '🇯🇵']), `tiles: flags in order (${flags.join('|')})`)
    check((await page.locator('#admin-grid img[src="x"]').count()) === 0, 'tiles: a malformed country is never markup')
    const foot = await page.textContent('footer')
    check(foot.includes('IP Geolocation by DB-IP') && (await page.locator('footer a[href="https://db-ip.com"]').count()) === 1, 'footer: credits DB-IP')
    if (SHOT) {
      await page.locator('#admin-grid').scrollIntoViewIfNeeded()
      await page.locator('#smile-admin').screenshot({ path: `${SHOT}-tiles.png` })
    }
    await ctx.close()
  }

  {
    // A device that joined before flags existed sees the about card (with the flag wording) once more.
    const old = JSON.stringify({ [BOX]: { join: JOIN, joined: true } })
    const { page, ctx } = await open(browser, `${ORIGIN}/?box=${BOX}`, server, { 'smilebox.boxes': old })
    await page.waitForTimeout(800)
    check(await page.isVisible('#smile-about'), 'joined before flags: the about card shows again')
    check((await page.textContent('#about-consent')).includes('flag'), 'joined before flags: it mentions the flag')
    await page.click('#join-btn')
    const stored = await page.evaluate(() => JSON.parse(localStorage.getItem('smilebox.boxes')))
    check(stored[BOX].consent === 2, 'after Join: this device has seen the current wording')
    await ctx.close()
    const now = JSON.stringify({ [BOX]: { join: JOIN, joined: true, consent: 2 } })
    const again = await open(browser, `${ORIGIN}/?box=${BOX}`, server, { 'smilebox.boxes': now })
    await again.page.waitForTimeout(800)
    check(await again.page.isHidden('#smile-about'), 'joined under the current wording: straight in')
    await again.ctx.close()
  }

  {
    // The on-device box: no flags anywhere.
    const { page, ctx } = await open(browser, `${ORIGIN}/?local=1`, server)
    await page.waitForTimeout(800)
    check(await page.isHidden('#smile-flag'), 'local box: no flag')
    await ctx.close()
  }

  await browser.close()
  console.log(failures ? `${failures} FAILED` : 'all passed')
  process.exit(failures ? 1 : 0)
})().catch(e => {
  console.error(e)
  process.exit(1)
})
