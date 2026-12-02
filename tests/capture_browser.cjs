// Auto capture in a shared box: the first-time notice (pauses auto capture until "Got it"), the
// short "Added" line after that, and "Your smiles this visit" with a remove on each. Self-contained:
// the page is served from this checkout, the box server is a stub and the camera is Chromium's fake.
// usage: NODE_PATH=<dir with playwright>/node_modules node tests/capture_browser.cjs [screenshot.png]
const { chromium } = require('playwright')
const fs = require('fs')
const path = require('path')
const ROOT = path.resolve(__dirname, '..')
const ORIGIN = 'https://smilebox.test'
const API = 'https://idvorkin--smilebox.us-east.modal.run'
const BOX = 'AbCdEfGhIjKlMnOp'
const JOIN = 'join-key-xyz'
const SHOT = process.argv[2] || ''
let failures = 0
const check = (ok, msg) => {
  console.log((ok ? 'PASS ' : 'FAIL ') + msg)
  if (!ok) failures++
}

// undoWindow: what the server says about the token's lifetime (0 = an older server that omits it).
function stubServer({ undoSeconds = 10, undoWindow = 3600 } = {}) {
  const smiles = [] // newest first
  const tokens = {}
  const images = {}
  const calls = []
  let n = 0
  const handler = route => {
    const req = route.request()
    const url = new URL(req.url())
    const h = req.headers()
    calls.push({ method: req.method(), path: url.pathname, token: h['x-undo-token'] || '', consent: h['x-consent'] || '' })
    const cors = { 'Access-Control-Allow-Origin': '*' }
    const json = (body, status = 200) => route.fulfill({ status, contentType: 'application/json', headers: cors, body: JSON.stringify(body) })
    if (req.method() === 'OPTIONS') return route.fulfill({ status: 204, headers: { ...cors, 'Access-Control-Allow-Headers': '*', 'Access-Control-Allow-Methods': '*' } })
    if (h['x-box-key'] !== JOIN) return json({ error: 'no such box, or wrong key' }, 403)
    const base = `/boxes/${BOX}/smiles`
    if (url.pathname === base && req.method() === 'POST') {
      const id = `${String(1800000000000 + ++n)}-abc${String(n).padStart(3, '0')}`
      smiles.unshift(id)
      tokens[id] = `tok-${n}`
      images[id] = req.postDataBuffer()
      return json({ id, created: 1800000000, undo_token: tokens[id], undo_seconds: undoSeconds, ...(undoWindow ? { undo_window_seconds: undoWindow } : {}) })
    }
    if (url.pathname === base) {
      return json({ role: 'member', smiles: smiles.map(id => ({ id, created: 1800000000 })), max_smiles: 100, hard_max_smiles: 500, when_full: 'reject', expires: null })
    }
    const undo = url.pathname.match(/^\/boxes\/\w+\/smiles\/([\w-]+)\/undo$/)
    if (undo && req.method() === 'DELETE') {
      const id = undo[1]
      if (!tokens[id] || tokens[id] !== h['x-undo-token']) return json({ error: 'too late' }, 403)
      delete tokens[id]
      smiles.splice(smiles.indexOf(id), 1)
      return json({ deleted: id })
    }
    const one = url.pathname.slice(base.length + 1)
    if (images[one]) return route.fulfill({ contentType: 'image/jpeg', headers: cors, body: images[one] })
    return json({ error: 'not stubbed' }, 404)
  }
  return { handler, calls, smiles, posts: () => calls.filter(c => c.method === 'POST').length }
}

async function open(browser, url, server, storage = {}) {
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
  await ctx.addInitScript(storage => {
    if (sessionStorage.getItem('__seeded')) return
    sessionStorage.setItem('__seeded', '1')
    for (const [k, v] of Object.entries(storage)) localStorage.setItem(k, v)
  }, storage)
  await page.goto(url)
  await page.waitForTimeout(500)
  // No face in the fake camera: hand the page a small picture instead of a cropped frame.
  await page.evaluate(() => {
    const c = document.createElement('canvas')
    c.width = c.height = 96
    const g = c.getContext('2d')
    g.fillStyle = '#ffc83d'
    g.fillRect(0, 0, 96, 96)
    g.strokeStyle = '#221d33'
    g.lineWidth = 8
    g.beginPath()
    g.arc(48, 40, 26, 0.15 * Math.PI, 0.85 * Math.PI)
    g.stroke()
    window.grabSmile = () => new Promise(r => c.toBlob(r, 'image/jpeg'))
  })
  return { page, ctx }
}

// Hold a smile through the whole countdown, on the page's own clock, well past any cooldown.
async function autoSmile(page) {
  await page.evaluate(() => {
    const t = performance.now() + 60000 * ++window.__smiles
    updateAutoCapture(true, t)
    updateAutoCapture(true, t + 3001)
  })
}

async function joinShared(browser, server) {
  const o = await open(browser, `${ORIGIN}/?box=${BOX}#k=${JOIN}`, server, { 'smilebox.autoCapture': 'on' })
  await o.page.click('#join-btn')
  await o.page.waitForFunction(() => share && !share.loading)
  await o.page.evaluate(() => (window.__smiles = 0))
  return o
}

;(async () => {
  const browser = await chromium.launch({ args: ['--use-fake-ui-for-media-stream', '--use-fake-device-for-media-stream'] })

  {
    // First auto capture: the notice, auto capture paused; "Got it"; then only the short line.
    const server = stubServer()
    const { page, ctx } = await joinShared(browser, server)
    check((await page.getAttribute('#auto-btn', 'aria-checked')) === 'true', 'shared: auto capture is on after Join')
    await autoSmile(page)
    await page.waitForSelector('#auto-notice:not([hidden])')
    check(server.posts() === 1, 'first auto capture: one smile uploaded')
    check(server.calls.find(c => c.method === 'POST').consent === '3', 'upload: says this device agreed to the face-grouping wording (X-Consent: 3)')
    check((await page.textContent('#auto-notice-text')).includes("Everyone with the box's link can see it"), 'notice: says who can see it')
    check(/^Remove my smile \(\d+\)$/.test(await page.textContent('#notice-undo')), 'notice: "Remove my smile (N)" with a countdown')
    check(await page.isHidden('#undo-row'), 'notice: the top undo button steps aside for it')
    check(await page.isHidden('#visit-smiles'), 'notice: visit list waits until it is gone')
    check(await page.evaluate(() => localStorage.getItem('smilebox.autoNoticeSeen') === '1'), 'notice: "seen" kept in localStorage')
    if (SHOT) {
      await page.locator('#smile-box').scrollIntoViewIfNeeded()
      await page.waitForTimeout(900) // let the capture flash and the notice's rise finish
      await page.evaluate(() => setCountdown('')) // the test's made-up clock keeps "Captured!" up
      await page.screenshot({ path: SHOT })
    }
    await autoSmile(page)
    await page.waitForTimeout(400)
    check(server.posts() === 1, 'notice up: a second held smile is not captured (paused)')
    check((await page.textContent('#smile-countdown')) === '' || (await page.textContent('#smile-countdown')).startsWith('Captured'), 'notice up: no countdown runs')
    await page.click('#notice-ok')
    check(await page.isHidden('#auto-notice'), '"Got it": the notice closes')
    check(await page.evaluate(() => !noticeUp && !noticePending), '"Got it": auto capture resumes')
    await autoSmile(page)
    await page.waitForFunction(() => share.smiles.length === 2)
    check(server.posts() === 2, 'second auto capture: uploaded')
    check(await page.isHidden('#auto-notice'), 'second auto capture: no notice')
    check(await page.isVisible('#undo-note') && (await page.textContent('#undo-note')) === 'Added. Others can see it.', 'second auto capture: the short "Added" line')
    check(await page.isVisible('#undo-btn'), 'second auto capture: the 10 s "Remove my smile" is there')
    await page.waitForFunction(() => document.querySelectorAll('#visit-list li').length === 2)
    check(await page.isVisible('#visit-smiles'), 'visit list: shows both smiles')
    const stored = await page.evaluate(() => [sessionStorage.getItem('smilebox.visitSmiles') || '', JSON.stringify(localStorage)])
    check(stored[0].includes('tok-1') && stored[0].includes('tok-2') && !stored[1].includes('tok-'), 'tokens: in sessionStorage, never localStorage')
    if (SHOT) {
      await page.waitForTimeout(900)
      await page.evaluate(() => setCountdown(''))
      await page.screenshot({ path: SHOT.replace(/\.png$/, '-visit.png') })
    }
    // Take the first (older) smile back from the visit list, long after its 10 s prompt.
    await page.locator('#visit-list li').nth(1).locator('button').click()
    await page.waitForFunction(() => share.smiles.length === 1)
    const del = server.calls.find(c => c.method === 'DELETE')
    check(del && del.token === 'tok-1' && del.path.endsWith('/undo'), 'visit list: Remove sends that smile\'s own token')
    check((await page.locator('#visit-list li').count()) === 1, 'visit list: the removed smile leaves the list')
    check(await page.isVisible('#undo-btn'), 'visit list: the newer smile\'s 10 s button is untouched')
    // The newest one, from its 10 s button: it leaves the list too (single use).
    await page.click('#undo-btn')
    await page.waitForFunction(() => share.smiles.length === 0)
    check(await page.isHidden('#visit-smiles'), 'undo button: the list empties and hides')
    check(await page.isHidden('#undo-note'), 'undo button: the short line goes with it')
    // A manual tap now: the short line, no notice.
    await page.evaluate(() => document.getElementById('capture-btn').click()) // hidden until the model loads
    await page.waitForFunction(() => share.smiles.length === 1)
    check(await page.isHidden('#auto-notice') && (await page.isVisible('#undo-note')), 'manual tap: the short line, no notice')
    await ctx.close()
  }

  {
    // The notice's own "Remove my smile" undoes it and lets auto capture go on.
    const server = stubServer()
    const { page, ctx } = await joinShared(browser, server)
    await autoSmile(page)
    await page.waitForSelector('#auto-notice:not([hidden])')
    await page.click('#notice-undo')
    await page.waitForFunction(() => share.smiles.length === 0)
    check(server.calls.some(c => c.method === 'DELETE' && c.token === 'tok-1'), 'notice remove: the smile is undone')
    check(await page.isHidden('#auto-notice') && (await page.evaluate(() => !noticeUp)), 'notice remove: notice closes, auto capture resumes')
    await autoSmile(page)
    await page.waitForFunction(() => share.smiles.length === 1)
    check(await page.isHidden('#auto-notice'), 'notice remove: the next auto capture shows no notice')
    await ctx.close()
  }

  {
    // The 10 s prompt runs out with the notice up: it closes and auto capture resumes.
    // An older server (no undo_window_seconds): nothing goes in the visit list.
    const server = stubServer({ undoSeconds: 1, undoWindow: 0 })
    const { page, ctx } = await joinShared(browser, server)
    await autoSmile(page)
    await page.waitForSelector('#auto-notice:not([hidden])')
    await page.waitForSelector('#auto-notice', { state: 'hidden', timeout: 3000 })
    check(await page.evaluate(() => !noticeUp && !noticePending), 'expiry: notice closes, auto capture resumes')
    check(await page.isHidden('#visit-smiles'), 'older server: no visit list')
    await ctx.close()
  }

  {
    // A failed upload doesn't leave auto capture paused.
    const server = stubServer()
    const { page, ctx } = await joinShared(browser, server)
    await page.route(`${API}/boxes/${BOX}/smiles`, route =>
      route.request().method() === 'POST' ? route.fulfill({ status: 500, headers: { 'Access-Control-Allow-Origin': '*' }, body: '' }) : server.handler(route)
    )
    await autoSmile(page)
    await page.waitForTimeout(500)
    check(await page.evaluate(() => !noticeUp && !noticePending), 'failed upload: no notice, auto capture not stuck')
    await ctx.close()
  }

  {
    // The on-device box: auto capture keeps the smile with no notice, no line, no list.
    const server = stubServer()
    const { page, ctx } = await open(browser, `${ORIGIN}/?local=1`, server, { 'smilebox.autoCapture': 'on' })
    await page.evaluate(() => (window.__smiles = 0))
    const before = await page.evaluate(() => mine.length)
    await autoSmile(page)
    await page.waitForFunction(n => mine.length === n + 1, before)
    check(await page.isHidden('#auto-notice'), 'local box: no notice')
    check(await page.isHidden('#undo-note') && (await page.isHidden('#visit-smiles')), 'local box: no line, no visit list')
    check(server.posts() === 0, 'local box: nothing uploaded')
    await ctx.close()
  }

  await browser.close()
  console.log(failures ? `${failures} FAILED` : 'all passed')
  process.exit(failures ? 1 : 0)
})().catch(e => {
  console.error(e)
  process.exit(1)
})
