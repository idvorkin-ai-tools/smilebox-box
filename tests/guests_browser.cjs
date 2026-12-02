// Optional guest sign-in in the page: the about card's optional sign-in, a signed-in capture landing
// in "My smiles" (with its flag), removing it from there with no box key, other boxes' smiles in
// the list, an older server without My smiles, and signing out. Self-contained: the page is served
// from this checkout, the box server is a stub and the camera is Chromium's fake.
// usage: NODE_PATH=<dir with playwright>/node_modules node tests/guests_browser.cjs [screenshot.png]
const { chromium } = require('playwright')
const fs = require('fs')
const path = require('path')
const ROOT = path.resolve(__dirname, '..')
const ORIGIN = 'https://smilebox.test'
const API = 'https://idvorkin--smilebox.us-east.modal.run'
const BOX = 'AbCdEfGhIjKlMnOp'
const OTHER_BOX = 'QrStUvWxYz012345'
const SHARED_BOX = 'NtEquRJ9fJYt1MpW' // the page's DEFAULT_BOX
const JOIN = 'join-key-xyz'
const SESSION = 'sbs_guest-session'
const GUEST = 'guest@example.com'
const SHOT = process.argv[2] || ''
let failures = 0
const check = (ok, msg) => {
  console.log((ok ? 'PASS ' : 'FAIL ') + msg)
  if (!ok) failures++
}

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

// boxes: { [boxId]: [{ id, country, owner: session|'' }] }, newest first. mySmiles: false = an older server.
function stubServer(images, { mySmiles = true } = {}) {
  const boxes = {
    [BOX]: [],
    [OTHER_BOX]: [{ id: '1799000000002-bbbb02', country: 'JP', owner: SESSION }],
    [SHARED_BOX]: [
      { id: '1799000000001-cccc01', country: 'US', owner: SESSION },
      { id: '1799000000000-cccc00', country: 'CA', owner: 'someone-else' },
    ],
  }
  const calls = []
  let n = 0
  const handler = route => {
    const req = route.request()
    const url = new URL(req.url())
    const h = req.headers()
    const call = { method: req.method(), path: url.pathname, key: h['x-box-key'] || '', session: h['x-session'] || '', body: req.postData() || '' }
    calls.push(call)
    const cors = { 'Access-Control-Allow-Origin': '*' }
    const json = (body, status = 200) => route.fulfill({ status, contentType: 'application/json', headers: cors, body: JSON.stringify(body) })
    const image = id => route.fulfill({ contentType: 'image/jpeg', headers: cors, body: images[parseInt(id.slice(-2), 16) % images.length] })
    if (req.method() === 'OPTIONS') return route.fulfill({ status: 204, headers: { ...cors, 'Access-Control-Allow-Headers': '*', 'Access-Control-Allow-Methods': '*' } })
    const signedIn = call.session === SESSION
    if (url.pathname === '/auth/code') return json({ sent: true })
    if (url.pathname === '/auth/code/verify') return json({ session: SESSION, email: GUEST, creator: false })
    if (url.pathname === '/auth/session') return json({ signed_out: true })
    if (url.pathname === '/me') return signedIn ? json({ email: GUEST, creator: false, boxes: [] }) : json({ error: 'not signed in' }, 401)
    if (url.pathname.startsWith('/me/smiles')) {
      if (!mySmiles) return json({ detail: 'Not Found' }, 404)
      if (!signedIn) return json({ error: 'not signed in' }, 401)
      if (call.key) return json({ error: 'a box key was sent to /me/smiles' }, 400) // never needed here
      if (url.pathname === '/me/smiles') {
        const list = Object.entries(boxes).flatMap(([box, ss]) =>
          ss.filter(s => s.owner === SESSION).map(s => ({ box, id: s.id, created: +s.id.slice(0, 13) / 1000, country: s.country }))
        )
        return json({ smiles: list.sort((a, b) => (a.id < b.id ? 1 : -1)) })
      }
      const [, , , box, id] = url.pathname.split('/')
      const i = (boxes[box] || []).findIndex(s => s.id === id && s.owner === SESSION)
      if (i < 0) return json({ error: 'no such smile' }, 404)
      if (req.method() === 'DELETE') {
        boxes[box].splice(i, 1)
        return json({ deleted: id })
      }
      return image(id)
    }
    if (call.key !== JOIN) return json({ error: 'no such box, or wrong key' }, 403)
    const base = `/boxes/${BOX}/smiles`
    if (url.pathname === base && req.method() === 'POST') {
      const id = `${1800000000000 + ++n}-aaa${String(n).padStart(3, '0')}`
      boxes[BOX].unshift({ id, country: 'FR', owner: call.session })
      return json({ id, created: 1800000000, country: 'FR', mine: signedIn, undo_token: `tok-${n}`, undo_seconds: 10, undo_window_seconds: 3600 })
    }
    if (url.pathname === base) {
      return json({ role: 'member', smiles: boxes[BOX].map(s => ({ id: s.id, created: 1800000000, country: s.country })), max_smiles: 100, hard_max_smiles: 500, when_full: 'reject', expires: null })
    }
    const i = boxes[BOX].findIndex(s => url.pathname === `${base}/${s.id}`)
    if (i >= 0) return image(boxes[BOX][i].id)
    return json({ error: 'not stubbed' }, 404)
  }
  return { handler, calls, boxes }
}

async function open(browser, url, server) {
  const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, deviceScaleFactor: 2, permissions: ['camera'] })
  const page = await ctx.newPage()
  page.on('dialog', d => d.accept())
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
  await page.waitForTimeout(500)
  await page.evaluate(() => {
    const c = document.createElement('canvas')
    c.width = c.height = 96
    const g = c.getContext('2d')
    g.fillStyle = '#ffc83d'
    g.fillRect(0, 0, 96, 96)
    window.grabSmile = () => new Promise(r => c.toBlob(r, 'image/jpeg'))
  })
  return { page, ctx }
}

async function signInByCode(page) {
  await page.fill('#code-email', GUEST)
  await page.click('#code-send')
  await page.waitForSelector('#code-verify-form:not([hidden])')
  await page.fill('#code-input', '123456')
  await page.click('#code-verify-form button[type=submit]')
  await page.waitForSelector('#account-in:not([hidden])')
}

;(async () => {
  const browser = await chromium.launch({ args: ['--use-fake-ui-for-media-stream', '--use-fake-device-for-media-stream'] })
  const images = await smileys(browser, ['#3b6fd8', '#d84b3b', '#3bd88a', '#a03bd8'])

  {
    const server = stubServer(images)
    const { page, ctx } = await open(browser, `${ORIGIN}/?box=${BOX}#k=${JOIN}`, server)
    // Signed out: the card offers sign-in as optional; nothing carries a session.
    check(await page.isVisible('#smile-about') && (await page.isVisible('#about-signin')), 'about card: offers an optional sign-in')
    check((await page.textContent('#about-consent')).includes('flag for the country'), 'about card: says a flag goes with the smile')
    check(server.calls.every(c => !c.session), 'signed out: no X-Session anywhere')
    await page.click('#about-signin')
    check(await page.isVisible('#smile-account'), 'about card: the link opens the sign-in panel')
    check((await page.textContent('#account-out')).includes("You don't need an account to join a box"), 'sign-in: says it is optional')
    await signInByCode(page)
    await page.waitForSelector('#my-smiles:not([hidden])')
    check(await page.isHidden('#account-boxes-title') && (await page.isVisible('#account-boxes-empty')), 'guest: no "Boxes you manage" heading, just the hint')
    let labels = await page.$$eval('#my-smiles-list .sb-mine-box', els => els.map(e => e.textContent))
    check(labels.length === 2 && labels[0].startsWith('A shared box') && labels[1] === 'The shared Smilebox', `My smiles: grouped by box (${labels.join(' | ')})`)
    check((await page.locator('#my-smiles-list .sb-tile').count()) === 2, "My smiles: only this account's smiles (not someone else's in the shared box)")

    // Join and capture while signed in: the smile is in My smiles, with its flag.
    await page.click('#join-btn')
    await page.waitForFunction(() => share && !share.loading)
    await page.evaluate(() => document.getElementById('capture-btn').click())
    await page.waitForFunction(() => share.smiles.length === 1)
    const post = server.calls.find(c => c.method === 'POST' && c.path.endsWith('/smiles'))
    check(post && post.session === SESSION, 'capture: the upload carries the session')
    check((await page.textContent('#undo-note')) === 'Added. Others can see it. Also in My smiles.', 'capture: says it is in My smiles')
    await page.waitForFunction(() => document.querySelectorAll('#my-smiles-list .sb-tile').length === 3)
    const first = page.locator('#my-smiles-list .sb-tile').first()
    check((await first.locator('.sb-flag').textContent()) === '🇫🇷', 'My smiles: the new smile shows its flag')
    await page.waitForFunction(() => [...document.querySelectorAll('#my-smiles-list .sb-tile img')].every(i => i.src.startsWith('blob:')))
    check(server.calls.filter(c => c.path.startsWith('/me/smiles/')).every(c => !c.key && c.session === SESSION), 'My smiles: thumbnails use the session, never a box key')
    if (SHOT) {
      await page.locator('#smile-account').scrollIntoViewIfNeeded()
      await page.waitForTimeout(300)
      await page.locator('#smile-account').screenshot({ path: SHOT })
    }

    // Remove the just-taken smile from My smiles: gone from the box too, and from the visit list.
    const newId = await page.evaluate(() => share.smiles[0].id)
    await first.locator('.sb-x').click()
    await page.waitForFunction(() => share.smiles.length === 0)
    const del = server.calls.find(c => c.method === 'DELETE' && c.path.startsWith('/me/smiles/'))
    check(del && del.path === `/me/smiles/${BOX}/${newId}` && !del.key, 'remove: DELETE /me/smiles/<box>/<id>, no box key')
    check((await page.locator('#my-smiles-list .sb-tile').count()) === 2, 'remove: the tile goes')
    check(await page.evaluate(() => !(visitSmiles[share.id] || []).length), 'remove: the visit list forgets it')
    // Remove one from another box this device never joined.
    await page.locator('#my-smiles-list .sb-tile').first().locator('.sb-x').click()
    await page.waitForFunction(() => document.querySelectorAll('#my-smiles-list .sb-tile').length === 1)
    check(server.boxes[OTHER_BOX].length === 0, 'remove: works for a box this device holds no key for')
    labels = await page.$$eval('#my-smiles-list .sb-mine-box', els => els.map(e => e.textContent))
    check(labels.length === 1 && labels[0] === 'The shared Smilebox', 'remove: an emptied box drops its heading')

    // Sign out: My smiles goes, and nothing carries the session after.
    await page.click('#signout-btn')
    await page.waitForSelector('#account-out:not([hidden])')
    check(await page.isHidden('#my-smiles'), 'sign out: My smiles hides')
    const before = server.calls.length
    await page.evaluate(() => document.getElementById('capture-btn').click())
    await page.waitForFunction(() => share.smiles.length === 1)
    check(server.calls.slice(before).every(c => !c.session), 'signed out: uploads carry no session')
    check((await page.textContent('#undo-note')) === 'Added. Others can see it.', 'signed out: the plain "Added" line')
    await ctx.close()
  }

  {
    // An older server without /me/smiles: sign-in works, the section stays hidden.
    const server = stubServer(images, { mySmiles: false })
    const { page, ctx } = await open(browser, `${ORIGIN}/?local=1`, server)
    await page.click('#account-btn')
    await signInByCode(page)
    await page.waitForTimeout(300)
    check(await page.isHidden('#my-smiles'), 'older server: no My smiles section')
    check((await page.textContent('#account-who')) === `Signed in as ${GUEST}`, 'older server: still signed in')
    await ctx.close()
  }

  await browser.close()
  console.log(failures ? `${failures} FAILED` : 'all passed')
  process.exit(failures ? 1 : 0)
})().catch(e => {
  console.error(e)
  process.exit(1)
})
