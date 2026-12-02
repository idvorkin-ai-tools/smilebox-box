// "View as a guest" (this tab only): an owner's device, signed in, with a creator key, switches to the
// view a brand-new visitor gets, uploads as a member with the public join key, and comes back, with
// localStorage byte-for-byte unchanged throughout. Also: Sign out drops the session on the server and
// says the owner link still works. Self-contained: the page is served from this checkout, the box
// server is a stub, the camera is Chromium's fake.
// usage: NODE_PATH=<dir with playwright>/node_modules node tests/guest_view_browser.cjs
const { chromium } = require('playwright')
const fs = require('fs')
const path = require('path')
const ROOT = path.resolve(__dirname, '..')
const ORIGIN = 'https://smilebox.test'
const API = 'https://idvorkin--smilebox.us-east.modal.run'
const BOX = 'NtEquRJ9fJYt1MpW' // the page's DEFAULT_BOX
const PUBLIC_JOIN = 'P4pgtpND1cUuc0yc6nkyorxj3kn2-3hM'
const OWNER = 'owner-key-secret'
const CREATOR = 'creator-key-secret'
const SESSION = 'sbs_owner-session'
const EMAIL = 'owner@example.com'
let failures = 0
const check = (ok, msg) => {
  console.log((ok ? 'PASS ' : 'FAIL ') + msg)
  if (!ok) failures++
}

const SEED = {
  'smilebox.boxes': JSON.stringify({ [BOX]: { join: PUBLIC_JOIN, owner: OWNER, joined: true, consent: 3 } }),
  'smilebox.creator': JSON.stringify(CREATOR),
  'smilebox.account': JSON.stringify({ session: SESSION, email: EMAIL, creator: true }),
}

;(async () => {
  const browser = await chromium.launch({ args: ['--use-fake-ui-for-media-stream', '--use-fake-device-for-media-stream'] })
  const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, permissions: ['camera'] })
  const page = await ctx.newPage()
  page.on('dialog', d => d.accept())
  page.on('pageerror', e => check(false, `page error: ${e.message}`))
  await page.addInitScript(seed => {
    if (!localStorage.getItem('smilebox.boxes')) for (const [k, v] of Object.entries(seed)) localStorage.setItem(k, v)
  }, SEED)
  const calls = []
  let signedOutOnServer = false
  const smiles = []
  await page.route(`${ORIGIN}/**`, route => {
    const p = new URL(route.request().url()).pathname
    if (p === '/' || p === '/index.html') return route.fulfill({ contentType: 'text/html', path: path.join(ROOT, 'index.html') })
    const file = path.join(ROOT, p)
    if (file.startsWith(ROOT) && fs.existsSync(file)) return route.fulfill({ path: file })
    return route.fulfill({ status: 404, body: '' })
  })
  await page.route(`${API}/**`, route => {
    const req = route.request()
    const url = new URL(req.url())
    const h = req.headers()
    const call = { method: req.method(), path: url.pathname, key: h['x-box-key'] || '', session: h['x-session'] || '' }
    calls.push(call)
    const cors = { 'Access-Control-Allow-Origin': '*' }
    const json = (body, status = 200) => route.fulfill({ status, contentType: 'application/json', headers: cors, body: JSON.stringify(body) })
    if (req.method() === 'OPTIONS') return route.fulfill({ status: 204, headers: { ...cors, 'Access-Control-Allow-Headers': '*', 'Access-Control-Allow-Methods': '*' } })
    if (url.pathname === '/auth/session') {
      signedOutOnServer = call.session === SESSION
      return json({ signed_out: true })
    }
    if (url.pathname === '/me') return json({ email: EMAIL, creator: true, boxes: [] })
    if (url.pathname.startsWith('/me/')) return json({ smiles: [] })
    const base = `/boxes/${BOX}/smiles`
    if (url.pathname.startsWith(`/boxes/${BOX}`) && call.key !== OWNER && call.key !== PUBLIC_JOIN) return json({ error: 'wrong key' }, 403)
    if (url.pathname === base && req.method() === 'POST') {
      smiles.unshift({ id: '1800000000001-aaa001', created: 1800000000, country: 'FR' })
      return json({ id: '1800000000001-aaa001', created: 1800000000, country: 'FR', mine: false, undo_token: 't', undo_seconds: 10, undo_window_seconds: 3600 })
    }
    if (url.pathname === base) {
      return json({ role: call.key === OWNER ? 'owner' : 'member', smiles, max_smiles: 100, hard_max_smiles: 500, when_full: 'reject', expires: null })
    }
    if (url.pathname === `/boxes/${BOX}/managers`) return json({ managers: [] })
    return json({ error: 'not stubbed' }, 404)
  })
  await page.route(/googleapis|github\.com|jsdelivr|fonts\.|umami/, route => route.abort())

  const stored = () => page.evaluate(() => JSON.stringify(Object.keys(localStorage).filter(k => k !== 'smilebox.sampleCount' && k !== 'smilebox.autoCapture' && k !== 'smilebox.autoNoticeSeen').sort().map(k => [k, localStorage.getItem(k)])))
  const guestFlag = () => page.evaluate(() => sessionStorage.getItem('smilebox.viewAsGuest'))

  // 1. The owner's own view.
  await page.goto(`${ORIGIN}/`)
  await page.waitForSelector('#smile-admin:not([hidden])')
  const before = await stored()
  check(before.includes(OWNER) && before.includes(CREATOR) && before.includes(SESSION), 'setup: owner key, creator key and session are stored')
  check(await page.isHidden('#guest-bar'), 'owner view: no guest bar')

  // 2. Switch from the owner view's link.
  await page.click('#guest-view-admin')
  await page.waitForSelector('#smile-about:not([hidden])')
  check((await guestFlag()) === '1', 'guest view: the flag is in sessionStorage')
  check(await page.isVisible('#guest-bar'), 'guest view: the bar shows')
  check((await page.textContent('#guest-bar')).includes('Viewing as a guest · Back to my view'), 'guest view: bar reads "Viewing as a guest · Back to my view"')
  check(await page.isVisible('#join-btn'), 'guest view: the about card offers Join')
  check(await page.isHidden('#smile-admin') && (await page.isHidden('#make-box-btn')) && (await page.isHidden('#my-box-btn')), 'guest view: no owner controls (admin, make box, my box)')
  check((await page.textContent('#account-btn')) === 'Sign in', 'guest view: the account button says Sign in')
  check((await stored()) === before, 'guest view: localStorage unchanged on entry')

  // 3. Join and upload as a member with the public join key.
  await page.evaluate(() => {
    const c = document.createElement('canvas')
    c.width = c.height = 96
    const g = c.getContext('2d')
    g.fillStyle = '#ffc83d'
    g.fillRect(0, 0, 96, 96)
    window.grabSmile = () => new Promise(r => c.toBlob(r, 'image/jpeg'))
  })
  await page.click('#join-btn')
  await page.waitForFunction(() => share && !share.loading)
  check(await page.evaluate(() => share.role === 'member' && !share.owner), 'guest view: joined as a member')
  const mark = calls.length
  await page.evaluate(() => document.getElementById('capture-btn').click())
  await page.waitForFunction(() => share.smiles.length === 1)
  const post = calls.slice(mark).find(c => c.method === 'POST')
  check(post && post.key === PUBLIC_JOIN, 'guest view: the upload carries the public join key')
  check(calls.slice(mark).every(c => c.key !== OWNER && !c.session), 'guest view: no owner key and no session after the switch')
  check((await stored()) === before, 'guest view: localStorage unchanged after joining and uploading')

  // 4. A reload stays a guest.
  await page.reload()
  await page.waitForSelector('#smile-about:not([hidden])')
  check(await page.isVisible('#guest-bar'), 'guest view: survives a reload in this tab')
  check((await stored()) === before, 'guest view: localStorage unchanged after reload')

  // 5. Back to my view.
  await page.click('#guest-back')
  await page.waitForSelector('#smile-admin:not([hidden])')
  check((await guestFlag()) === null, 'back: the flag is cleared')
  check(await page.isHidden('#guest-bar'), 'back: the bar goes')
  check(await page.isHidden('#smile-about'), 'back: no about card')
  check((await stored()) === before, 'back: localStorage unchanged')

  // 6. The account panel's switch.
  await page.click('#account-btn')
  check(await page.isVisible('#guest-view-account'), 'account panel: has "View as a guest"')
  check(await page.isVisible('#signout-note') && (await page.textContent('#signout-note')).includes('owner link still works on this device'), 'account panel: says the owner link still works on this device')
  await page.click('#guest-view-account')
  await page.waitForSelector('#smile-about:not([hidden])')
  check(await page.isVisible('#guest-bar'), 'account panel: the switch enters guest view')
  await page.click('#guest-back')
  await page.waitForSelector('#smile-admin:not([hidden])')

  // 7. Sign out: server session dropped, local session gone, owner key kept.
  await page.click('#account-btn')
  await page.click('#signout-btn')
  await page.waitForSelector('#account-out:not([hidden])')
  check(signedOutOnServer, 'sign out: DELETE /auth/session carried the session')
  const after = JSON.parse(await stored())
  check(!after.some(([k]) => k === 'smilebox.account'), 'sign out: the local session is gone')
  check(after.some(([k, v]) => k === 'smilebox.boxes' && v.includes(OWNER)) && after.some(([k]) => k === 'smilebox.creator'), 'sign out: owner key and creator key stay')
  check((await page.textContent('#account-error')).includes('owner link still works on this device'), 'sign out: says plainly the owner link still works')
  check(await page.isVisible('#smile-admin'), 'sign out: the owner view still opens')

  await browser.close()
  console.log(failures ? `${failures} FAILED` : 'all passed')
  process.exit(failures ? 1 : 0)
})().catch(e => {
  console.error(e)
  process.exit(1)
})
