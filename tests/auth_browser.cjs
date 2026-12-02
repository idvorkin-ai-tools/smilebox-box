// Owner sign-in in the page: email code, Google return (nonce-checked), co-manager view, claiming a
// box and adding a co-manager. Self-contained: the page is served from this checkout through
// Playwright routes and the box server is a stub, so nothing leaves the machine.
// usage: NODE_PATH=<dir with playwright>/node_modules node tests/auth_browser.cjs
const { chromium } = require('playwright')
const fs = require('fs')
const path = require('path')
const ROOT = path.resolve(__dirname, '..')
const ORIGIN = 'https://smilebox.test'
const API = 'https://idvorkin--smilebox.us-east.modal.run'
const BOX = 'AbCdEfGhIjKlMnOp'
const JOIN = 'join-key-xyz'
const OWNER_KEY = 'owner-key-xyz'
const SESSION = 'sbs_test-session'
const ME = 'owner@example.com'
let failures = 0
const check = (ok, msg) => {
  console.log((ok ? 'PASS ' : 'FAIL ') + msg)
  if (!ok) failures++
}

// A stub box server. `roles` says what the session and each key open on BOX.
function stubServer({ sessionRole = null, managers = [] } = {}) {
  const calls = []
  const state = { managers: [...managers] }
  const handler = route => {
    const req = route.request()
    const url = new URL(req.url())
    const h = req.headers()
    const call = { method: req.method(), path: url.pathname, key: h['x-box-key'] || '', session: h['x-session'] || '', body: req.postData() || '' }
    calls.push(call)
    const json = (body, status = 200) => route.fulfill({ status, contentType: 'application/json', headers: { 'Access-Control-Allow-Origin': '*' }, body: JSON.stringify(body) })
    if (req.method() === 'OPTIONS') return route.fulfill({ status: 204, headers: { 'Access-Control-Allow-Origin': '*', 'Access-Control-Allow-Headers': '*', 'Access-Control-Allow-Methods': '*' } })
    if (url.pathname === '/auth/code') return json({ sent: true })
    if (url.pathname === '/auth/code/verify') {
      const b = JSON.parse(call.body)
      return b.code === '123456' ? json({ session: SESSION, email: b.email.toLowerCase(), creator: false }) : json({ error: "that code isn't right, or it expired" }, 400)
    }
    if (url.pathname === '/auth/google') return json({ url: `${ORIGIN}/fake-google` })
    if (url.pathname === '/me') {
      if (call.session !== SESSION) return json({ error: 'not signed in' }, 401)
      return json({ email: ME, creator: false, boxes: sessionRole ? [{ id: BOX, role: sessionRole, created: 1800000000 }] : [] })
    }
    if (url.pathname === '/auth/session') return json({ signed_out: true })
    if (url.pathname === `/boxes/${BOX}/managers`) {
      const b = JSON.parse(call.body)
      state.managers = state.managers.filter(m => m.email !== b.email)
      if (b.role) state.managers.push({ email: b.email, role: b.role })
      return json({ managers: state.managers })
    }
    if (url.pathname === `/boxes/${BOX}/smiles`) {
      let role = null
      if (call.key === OWNER_KEY) role = 'owner'
      else if (call.key === JOIN) role = 'member'
      if (call.session === SESSION && sessionRole && (!role || sessionRole === 'owner')) role = sessionRole
      if (!role) return json({ error: 'no such box, or wrong key' }, 403)
      return json({ role, smiles: [], max_smiles: 100, hard_max_smiles: 500, when_full: 'reject', expires: null, ...(role === 'owner' ? { managers: state.managers } : {}) })
    }
    return json({ error: 'not stubbed' }, 404)
  }
  return { calls, handler, state }
}

async function open(browser, url, server, { sessionStorage: ss = {}, storage = {} } = {}) {
  const ctx = await browser.newContext()
  const page = await ctx.newPage()
  page.on('dialog', d => d.accept())
  await page.route(`${ORIGIN}/**`, route => {
    const p = new URL(route.request().url()).pathname
    if (p === '/' || p === '/index.html') return route.fulfill({ contentType: 'text/html', path: path.join(ROOT, 'index.html') })
    if (p === '/fake-google') return route.fulfill({ contentType: 'text/html', body: '<p>google</p>' })
    const file = path.join(ROOT, p)
    if (file.startsWith(ROOT) && fs.existsSync(file)) return route.fulfill({ path: file })
    return route.fulfill({ status: 404, body: '' })
  })
  await page.route(`${API}/**`, server.handler)
  await page.route(/googleapis|github\.com|jsdelivr|fonts\./, route => route.abort())
  if (Object.keys(ss).length || Object.keys(storage).length) {
    await ctx.addInitScript(([ss, storage]) => {
      if (sessionStorage.getItem('__seeded')) return
      sessionStorage.setItem('__seeded', '1')
      for (const [k, v] of Object.entries(ss)) sessionStorage.setItem(k, v)
      for (const [k, v] of Object.entries(storage)) localStorage.setItem(k, v)
    }, [ss, storage])
  }
  await page.goto(url)
  await page.waitForTimeout(800)
  return { page, ctx }
}

;(async () => {
  const browser = await chromium.launch()

  {
    // A guest never sends a session and sees only the header link.
    const server = stubServer()
    const { page, ctx } = await open(browser, `${ORIGIN}/?box=${BOX}#k=${JOIN}`, server)
    check(await page.isVisible('#smile-about'), 'guest: about card shows')
    check(!(await page.isVisible('#smile-account')), 'guest: sign-in panel stays closed')
    check(server.calls.every(c => !c.session), 'guest: no X-Session on any request')
    await ctx.close()
  }

  {
    // Email code sign-in, then a co-manager opens the box with no key on this device.
    const server = stubServer({ sessionRole: 'manager' })
    const { page, ctx } = await open(browser, `${ORIGIN}/?local=1`, server)
    await page.click('#account-btn')
    await page.fill('#code-email', 'Owner@Example.com')
    await page.click('#code-send')
    await page.waitForSelector('#code-verify-form:not([hidden])')
    await page.fill('#code-input', '000000')
    await page.click('#code-verify-form button[type=submit]')
    await page.waitForTimeout(300)
    check((await page.textContent('#account-error')).includes("isn't right"), 'code: a wrong code shows the error')
    await page.fill('#code-input', '123456')
    await page.click('#code-verify-form button[type=submit]')
    await page.waitForSelector('#account-in:not([hidden])')
    check((await page.textContent('#account-btn')) === ME, 'code: header shows the signed-in email')
    const stored = await page.evaluate(() => JSON.parse(localStorage.getItem('smilebox.account')))
    check(stored && stored.session === SESSION && stored.email === ME, 'code: session kept in localStorage')
    check((await page.textContent('#account-boxes')).includes('co-manager'), 'code: My boxes lists the managed box')
    await page.click('#account-boxes button')
    await page.waitForSelector('#smile-admin:not([hidden])')
    const boxCalls = server.calls.filter(c => c.path === `/boxes/${BOX}/smiles`)
    check(boxCalls.length > 0 && boxCalls.every(c => c.session === SESSION && !c.key), 'co-manager: box opened by session alone')
    check(await page.isHidden('#admin-delete-box'), 'co-manager: no "Delete this box"')
    check(await page.isHidden('#admin-owner-link'), 'co-manager: no owner link to copy')
    check(await page.isHidden('#admin-people'), 'co-manager: cannot change who manages')
    check(await page.isVisible('#admin-rotate'), 'co-manager: can make a join link')
    await page.click('#account-btn')
    await page.click('#signout-btn')
    await page.waitForTimeout(300)
    check((await page.textContent('#account-btn')) === 'Owner sign-in', 'sign out: header back to "Owner sign-in"')
    check(await page.isHidden('#smile-admin'), 'sign out: a box opened only by the account closes')
    check(await page.evaluate(() => localStorage.getItem('smilebox.account') === null), 'sign out: session forgotten')
    await ctx.close()
  }

  {
    // An owner link plus a signed-in account: claim the box, add a co-manager.
    const server = stubServer()
    const { page, ctx } = await open(browser, `${ORIGIN}/?box=${BOX}#k=${JOIN}&owner=${OWNER_KEY}`, server, {
      storage: { 'smilebox.account': JSON.stringify({ session: SESSION, email: ME, creator: false }) },
    })
    await page.waitForSelector('#smile-admin:not([hidden])')
    const firstOwnerCheck = server.calls.find(c => c.key === OWNER_KEY)
    check(firstOwnerCheck && !firstOwnerCheck.session, "owner link: the key's role is checked without the session")
    check(await page.isVisible('#admin-people'), 'owner: sees who manages the box')
    check(await page.isVisible('#admin-claim'), 'owner: "Link to my account" offered')
    await page.click('#admin-claim')
    await page.waitForTimeout(300)
    const claim = server.calls.find(c => c.path.endsWith('/managers'))
    check(claim && JSON.parse(claim.body).role === 'owner' && JSON.parse(claim.body).email === ME && claim.key === OWNER_KEY, 'claim: PATCH with own email as owner, sent with the owner key')
    check(await page.isHidden('#admin-claim'), 'claim: button goes once linked')
    await page.fill('#managers-email', 'helper@example.com')
    await page.click('#managers-form button[type=submit]')
    await page.waitForTimeout(300)
    check((await page.textContent('#admin-managers')).includes('helper@example.com (co-manager)'), 'add: co-manager listed')
    await ctx.close()
  }

  {
    // Back from Google with the nonce this tab stored: signed in, fragment gone.
    const server = stubServer({ sessionRole: 'owner' })
    const { page, ctx } = await open(browser, `${ORIGIN}/?local=1#session=${SESSION}&nonce=abcdefabcdefabcdef12`, server, {
      sessionStorage: { 'smilebox.signinNonce': 'abcdefabcdefabcdef12' },
    })
    await page.waitForTimeout(300)
    check(!(await page.evaluate(() => location.hash)), 'google: fragment stripped')
    check((await page.textContent('#account-btn')) === ME, 'google: signed in')
    check(await page.isVisible('#account-in'), 'google: panel open on My boxes')
    await ctx.close()
  }

  {
    // A session link this tab didn't start (login CSRF) is ignored.
    const server = stubServer({ sessionRole: 'owner' })
    const { page, ctx } = await open(browser, `${ORIGIN}/?local=1#session=${SESSION}&nonce=abcdefabcdefabcdef12`, server)
    check((await page.textContent('#account-btn')) === 'Owner sign-in', 'google: session without a matching nonce is ignored')
    await page.waitForTimeout(300)
    const used = server.calls.filter(c => c.session)
    check(used.length === 1 && used[0].method === 'DELETE' && used[0].path === '/auth/session', 'google: the foreign session is only ever sent to be revoked')
    check((await page.textContent('#account-error')).includes("wasn't started on this device"), 'google: says why')
    await ctx.close()
  }

  {
    // Starting Google: the nonce stored is the one sent, and return_to is this page.
    const server = stubServer()
    const { page, ctx } = await open(browser, `${ORIGIN}/?local=1`, server)
    await page.click('#account-btn')
    await Promise.all([page.waitForURL(`${ORIGIN}/fake-google`), page.click('#google-btn')])
    const start = JSON.parse(server.calls.find(c => c.path === '/auth/google').body)
    const nonce = await page.evaluate(() => sessionStorage.getItem('smilebox.signinNonce'))
    check(start.nonce === nonce && /^[0-9a-f]{36}$/.test(nonce), 'google start: nonce kept in sessionStorage and sent')
    check(start.return_to === `${ORIGIN}/?local=1`, 'google start: returns to this page, no fragment')
    await ctx.close()
  }

  {
    // Cold server: "Loading smiles" shows while the list is on its way, then gives way to the empty state.
    const server = stubServer({ sessionRole: 'owner' })
    const slow = route => setTimeout(() => server.handler(route), 2500)
    const { page, ctx } = await open(browser, `${ORIGIN}/?box=${BOX}`, { handler: r => (new URL(r.request().url()).pathname === `/boxes/${BOX}/smiles` ? slow(r) : server.handler(r)) }, {
      storage: { 'smilebox.account': JSON.stringify({ session: SESSION, email: ME, creator: false }) },
    })
    await page.waitForTimeout(500)
    check(await page.isVisible('#smile-loading'), 'loading: "Loading smiles" shows while the list is slow')
    check((await page.textContent('#smile-loading')).includes('Loading smiles'), 'loading: the words are there')
    check(await page.isHidden('#smile-empty'), 'loading: the empty message waits its turn')
    await page.waitForSelector('#smile-loading', { state: 'hidden', timeout: 8000 })
    check(await page.isVisible('#smile-empty'), 'loading: gone once the (empty) list arrives, empty message shows')
    await ctx.close()
  }

  {
    // The list is quick but the first smile's picture is slow: still "Loading smiles", then the smile.
    const server = stubServer({ sessionRole: 'owner' })
    const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==', 'base64')
    const handler = route => {
      const p = new URL(route.request().url()).pathname
      if (p === `/boxes/${BOX}/smiles` && route.request().method() === 'GET') {
        return route.fulfill({ status: 200, contentType: 'application/json', headers: { 'Access-Control-Allow-Origin': '*' }, body: JSON.stringify({ role: 'owner', smiles: [{ id: 'one' }], max_smiles: 100, hard_max_smiles: 500, when_full: 'reject', expires: null, managers: [] }) })
      }
      if (p === `/boxes/${BOX}/smiles/one`) return setTimeout(() => route.fulfill({ status: 200, contentType: 'image/png', headers: { 'Access-Control-Allow-Origin': '*' }, body: png }), 2000)
      return server.handler(route)
    }
    const { page, ctx } = await open(browser, `${ORIGIN}/?box=${BOX}`, { handler }, {
      storage: { 'smilebox.account': JSON.stringify({ session: SESSION, email: ME, creator: false }) },
    })
    await page.waitForTimeout(300)
    check(await page.isVisible('#smile-loading'), 'loading: still shown while the first smile downloads')
    await page.waitForSelector('#smile-loading', { state: 'hidden', timeout: 8000 })
    check(await page.evaluate(() => document.getElementById('smile-box').dataset.shown === 'box-one'), 'loading: gone as the smile appears')
    check(await page.isHidden('#smile-empty'), 'loading: no empty message with a smile showing')
    await ctx.close()
  }

  {
    // A box that errors out (gone) drops the loading face too.
    const server = stubServer()
    const { page, ctx } = await open(browser, `${ORIGIN}/?box=${BOX}#k=wrong-key`, server)
    check(await page.isHidden('#smile-loading'), 'loading: not stuck after a refused box link')
    await ctx.close()
  }

  await browser.close()
  console.log(failures ? `${failures} FAILED` : 'all passed')
  process.exit(failures ? 1 : 0)
})()
