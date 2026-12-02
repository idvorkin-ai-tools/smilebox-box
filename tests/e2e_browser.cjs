// End-to-end against the live server with two headless Chromium phones and a fake camera.
// usage: PAGE=http://localhost:4000/smilebox CLIP=/path/face.y4m NODE_PATH=<dir with playwright>/node_modules node tests/e2e_browser.cjs
// The creator secret is read from ~/.config/smilebox/creator-secret and never printed.
const { chromium } = require('playwright')
const fs = require('fs')
const os = require('os')
const PAGE = process.env.PAGE || 'http://localhost:4612/smilebox'
const API = 'https://idvorkin--smilebox.us-east.modal.run'
const CREATOR = fs.readFileSync(`${os.homedir()}/.config/smilebox/creator-secret`, 'utf8').trim()
const DIR = process.env.OUT || require('os').tmpdir() // screenshots go here
let failures = 0
const check = (ok, msg) => { console.log((ok ? 'PASS ' : 'FAIL ') + msg); if (!ok) failures++ }
const DEFAULT_BOX = 'NtEquRJ9fJYt1MpW' // the shared Smilebox the bare page opens; this test never uploads to it
const KNOWN = /bootstrap\.bundle|recent-posts container not found|TensorFlow Lite XNNPACK|Failed to load resource.*(403|409)/

async function newUser(browser, name) {
  const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, deviceScaleFactor: 2, permissions: ['camera'] })
  const page = await ctx.newPage()
  // Keep test runs out of the live usage counts: answer Umami's /api/send locally.
  await page.route('https://idvorkin--smilebox-umami.us-east.modal.run/**', r => r.fulfill({ contentType: 'application/json', body: '{}' }))
  page.errors = []
  page.on('console', m => { if (m.type() === 'error' && !KNOWN.test(m.text())) page.errors.push(`${name} console: ${m.text().slice(0, 160)}`) })
  page.on('pageerror', e => /bootstrap\.bundle/.test(e.stack || '') || page.errors.push(`${name} pageerror: ${(e.stack || e.message).slice(0, 400)}`))
  page.on('dialog', d => d.accept())
  return page
}
const capture = async page => {
  const before = await page.evaluate(() => share.smiles.length)
  await page.locator('#capture-btn').waitFor({ state: 'visible', timeout: 60000 })
  await page.locator('#capture-btn').click()
  return before
}
const status = (page, path, opts) => page.evaluate(async ([url, opts]) => (await fetch(url, opts)).status, [API + path, opts || {}])

let cleanup = null // the box this run made; deleted below if the run dies before its own delete step

;(async () => {
  const browser = await chromium.launch({ args: ['--use-fake-ui-for-media-stream', '--use-fake-device-for-media-stream',
    `--use-file-for-fake-video-capture=${require("path").resolve(process.env.CLIP)}`, '--ignore-gpu-blocklist', '--enable-unsafe-swiftshader'] })
  const A = await newUser(browser, 'A')
  const B = await newUser(browser, 'B')

  // The bare page opens the shared Smilebox behind the about card, and nothing is sent before Join.
  {
    const P = await newUser(browser, 'P')
    const apiCalls = []
    P.on('request', r => r.url().startsWith(API) && apiCalls.push(`${r.method()} ${new URL(r.url()).pathname}`))
    await P.route(`${API}/boxes/${DEFAULT_BOX}/smiles`, r => (r.request().method() === 'POST' ? r.abort() : r.continue()))
    await P.goto(PAGE)
    await P.locator('#smile-about').waitFor({ state: 'visible', timeout: 20000 })
    check(await P.evaluate(id => linkedBox === id && !cameraStarted, DEFAULT_BOX), 'bare page: about card for the shared Smilebox, camera off')
    check(/everyone who opens this site/.test(await P.textContent('#about-consent')), 'bare page: consent line says the box is public')
    check(apiCalls.length === 0, `bare page: nothing sent to the box server before Join (${apiCalls.join(', ') || 'none'})`)
    await P.screenshot({ path: `${DIR}/s0_default_about.png` })
    await P.locator('#join-btn').click()
    await P.waitForFunction(id => share && share.id === id && share.role === 'member', DEFAULT_BOX, { timeout: 20000 })
    check(!apiCalls.some(c => c.startsWith('POST')), 'joined the shared Smilebox as a member, nothing uploaded')
    await P.context().close()

    // ?local=1: the on-device box. A captured smile never reaches the server.
    const L = await newUser(browser, 'L')
    const localCalls = []
    L.on('request', r => r.url().startsWith(API) && localCalls.push(r.url()))
    await L.goto(`${PAGE}?local=1`)
    await L.waitForFunction(() => debug.status === 'running', null, { timeout: 60000 })
    check(await L.evaluate(() => app.dataset.mode === 'local' && document.getElementById('smile-about').hidden), '?local=1: local box, no about card')
    await L.locator('#capture-btn').waitFor({ state: 'visible', timeout: 60000 })
    await L.locator('#capture-btn').click()
    await L.waitForFunction(() => mine.length === 1, null, { timeout: 15000 })
    await L.waitForTimeout(1500)
    check(localCalls.length === 0, `?local=1: captured a smile on the device and nothing went to the box server (${localCalls.length} requests)`)
    await L.context().close()

    // The owner's device (owner key stored for the shared box) skips the card and gets the owner view.
    // The key here is fake and the server's answer is mocked, so the live box is never touched.
    const O = await newUser(browser, 'O')
    await O.addInitScript(id => localStorage.setItem('smilebox.boxes', JSON.stringify({ [id]: { join: 'fake-join', owner: 'fake-owner', joined: true } })), DEFAULT_BOX)
    await O.route(`${API}/**`, r => r.request().method() === 'GET' && r.request().url().endsWith(`/boxes/${DEFAULT_BOX}/smiles`)
      ? r.fulfill({ status: 200, contentType: 'application/json', headers: { 'Access-Control-Allow-Origin': '*' },
        body: JSON.stringify({ role: r.request().headers()['x-box-key'] === 'fake-owner' ? 'owner' : 'member', smiles: [], max_smiles: 100, hard_max_smiles: 500, when_full: 'reject', expires: 0 }) })
      : r.abort())
    await O.goto(PAGE)
    await O.waitForFunction(() => share && share.role === 'owner', null, { timeout: 20000 })
    check(await O.locator('#smile-about').isHidden() && await O.locator('#smile-admin').isVisible(), "owner's device: no about card, owner view of the shared Smilebox")
    check(await O.evaluate(id => JSON.parse(localStorage.getItem('smilebox.boxes'))[id].owner === 'fake-owner', DEFAULT_BOX), "owner's device: stored owner key untouched")
    await O.context().close()
  }

  // A: a creator link unlocks "Make a shared box", and the secret leaves the address bar.
  await A.goto(`${PAGE}?local=1`)
  check(await A.locator('#make-box-btn').isHidden(), 'no "Make a shared box" without the creator secret')
  check(await status(A, '/boxes', { method: 'POST' }) === 403, 'create without the creator secret is 403')
  await A.goto(`${PAGE}?local=1#creator=${CREATOR}`)
  await A.locator('#make-box-btn').waitFor({ state: 'visible' })
  check(!(await A.evaluate(() => location.href)).includes('#'), 'creator secret stripped from the URL')
  await A.locator('#smilebox-app').evaluate(e => e.scrollIntoView())
  await A.screenshot({ path: `${DIR}/s1_creator_local.png` })
  await A.locator('#make-box-btn').click()
  await A.waitForFunction(() => share && share.role === 'owner', null, { timeout: 20000 })
  const boxId = await A.evaluate(() => share.id)
  cleanup = { boxId, ownerKey: await A.evaluate(() => share.owner) }
  check(/^[\w-]{16}$/.test(boxId), 'A made a box and is its owner')
  await A.waitForFunction(() => document.querySelector('#share-qr svg'), null, { timeout: 15000 })
  check(true, 'QR code rendered')
  await A.waitForFunction(() => debug.status === 'running', null, { timeout: 60000 }).catch(async e => { console.log('A debug:', await A.evaluate(() => JSON.stringify(debug)), A.errors); throw e })
  await capture(A)
  await A.waitForFunction(() => share.smiles.length === 1, null, { timeout: 20000 })
  check(true, 'A captured a smile into the box')
  await A.waitForTimeout(2500)
  await A.locator('#smilebox-app').evaluate(e => e.scrollIntoView())
  await A.screenshot({ path: `${DIR}/s2_owner_box.png` })
  await A.locator('#smile-share').scrollIntoViewIfNeeded()
  await A.screenshot({ path: `${DIR}/s3_share_card.png` })
  const joinLink = await A.evaluate(() => joinLink())

  // Box ids aren't secret: a link with junk keys must not overwrite the owner's working keys.
  await A.goto(`${PAGE}?box=${boxId}#k=junk&owner=junk`)
  await A.waitForFunction(() => share && share.role === 'owner', null, { timeout: 20000 })
  check(await A.evaluate(() => /kept the key/.test(document.getElementById('smile-toast').textContent)), 'a junk-key link keeps the owner key (owner still manages the box)')
  check(await A.evaluate(id => JSON.parse(localStorage.getItem('smilebox.boxes'))[id].owner !== 'junk', boxId), 'stored owner key not overwritten')

  // B: the join link opens the about card first; the camera waits for "Join the box".
  await B.goto(joinLink)
  await B.locator('#smile-about').waitFor({ state: 'visible' })
  check(!(await B.evaluate(() => location.href)).includes('#'), 'join key stripped from the URL')
  check(await B.evaluate(() => !cameraStarted), 'camera not started before joining')
  await B.waitForTimeout(800)
  await B.screenshot({ path: `${DIR}/s4_about_card.png` })
  await B.locator('#join-btn').click()
  await B.waitForFunction(() => share && share.role === 'member' && share.smiles.length === 1, null, { timeout: 20000 })
  await B.waitForFunction(() => (document.getElementById('smile-box').dataset.shown || '').startsWith('box-'), null, { timeout: 20000 })
  check(true, "B joined and sees A's smile in the loop")
  check(await B.locator('#smile-admin').isHidden(), 'B has no admin view')
  await B.waitForFunction(() => debug.status === 'running', null, { timeout: 60000 })
  await capture(B)
  await B.waitForFunction(() => share.smiles.length === 2, null, { timeout: 20000 })
  check(true, 'B captured a smile into the box')
  await B.waitForTimeout(2000)
  await B.screenshot({ path: `${DIR}/s5_member_box.png` })

  // "Remove my smile": B captures again, taps Remove within 10 s, and the smile is gone for everyone.
  await capture(B)
  await B.waitForFunction(() => share.smiles.length === 3 && !document.getElementById('undo-btn').hidden, null, { timeout: 20000 })
  check(/Remove my smile \(\d+\)/.test(await B.textContent('#undo-btn')), 'B sees "Remove my smile" with a countdown')
  await B.screenshot({ path: `${DIR}/s5b_undo.png` })
  const removedId = await B.evaluate(() => undo.id)
  await B.locator('#undo-btn').click()
  await B.waitForFunction(id => !share.smiles.some(s => s.id === id) && share.smiles.length === 2, removedId, { timeout: 15000 })
  await A.waitForFunction(id => share.smiles.length === 2 && !share.smiles.some(s => s.id === id), removedId, { timeout: 20000 })
  check(await B.locator('#undo-btn').isHidden(), "B removed their smile; it's gone for A too and the button is hidden")

  // A join key dressed up as an owner key (#owner=<join key>) must still show the about card,
  // and must not be stored as an owner key.
  const C = await newUser(browser, 'C')
  const joinKey = await A.evaluate(() => share.join)
  await C.goto(`${PAGE}?box=${boxId}#owner=${joinKey}`)
  await C.locator('#smile-about').waitFor({ state: 'visible', timeout: 20000 })
  check(await C.evaluate(() => !cameraStarted), 'a fake owner link still shows the about card, camera off')
  check(await C.evaluate(id => !JSON.parse(localStorage.getItem('smilebox.boxes'))[id].owner, boxId), 'a fake owner key is stored as a join key')
  await C.context().close()

  // A returning member with auto capture left on: no auto upload until a tap on this visit.
  await B.evaluate(() => localStorage.setItem('smilebox.autoCapture', 'on'))
  await B.goto(`${PAGE}?box=${boxId}`)
  await B.waitForFunction(() => share && share.role === 'member' && debug.status === 'running', null, { timeout: 60000 })
  const beforeAuto = await B.evaluate(() => share.smiles.length)
  await B.waitForTimeout(6000) // the fake camera smiles the whole time
  check(await B.evaluate(n => share.smiles.length === n && document.getElementById('auto-btn').getAttribute('aria-checked') === 'false', beforeAuto),
    'auto capture stays off in a shared box until tapped on this visit')
  await B.evaluate(() => localStorage.setItem('smilebox.autoCapture', 'off'))

  // B can't delete or administer; a bad key is 403.
  const [bKey, someId] = await B.evaluate(() => [share.key, share.smiles[0].id])
  check(await status(B, `/boxes/${boxId}/smiles/${someId}`, { method: 'DELETE', headers: { 'X-Box-Key': bKey } }) === 403, 'B deleting a smile is 403')
  check(await status(B, `/boxes/${boxId}`, { method: 'DELETE', headers: { 'X-Box-Key': bKey } }) === 403, 'B deleting the box is 403')
  check(await status(B, `/boxes/${boxId}/smiles`, { headers: { 'X-Box-Key': 'not-the-key' } }) === 403, 'a bad key is 403')

  // A sees B's smile, sets the cap to 2, and B's next capture is refused as full.
  await A.waitForFunction(() => share.smiles.length === 2 && document.querySelectorAll('#admin-grid .sb-tile img[src^="blob:"]').length === 2, null, { timeout: 20000 })
  check(true, "A sees B's smile in the admin grid")
  check((await A.textContent('#admin-count')).trim() === '2 / 100', 'admin count reads 2 / 100')
  await A.fill('#admin-max', '2')
  await A.locator('#admin-max').dispatchEvent('change')
  await A.waitForFunction(() => share.settings.max === 2, null, { timeout: 10000 })
  await capture(B)
  await B.waitForFunction(() => /full/.test(document.getElementById('smile-toast').textContent), null, { timeout: 15000 })
  check(await B.evaluate(() => share.smiles.length === 2 && /2 smiles/.test(document.getElementById('smile-toast').textContent)), 'cap enforced: B is told the box is full, with the new cap')
  await B.screenshot({ path: `${DIR}/s6_box_full.png` })

  // A deletes one smile from the admin view; B sees it go on the next poll.
  await A.locator('#smile-admin').scrollIntoViewIfNeeded()
  await A.screenshot({ path: `${DIR}/s7_admin.png` })
  await A.locator('#admin-grid .sb-tile .sb-x').first().click()
  await A.waitForFunction(() => share.smiles.length === 1, null, { timeout: 15000 })
  await B.waitForFunction(() => share.smiles.length === 1, null, { timeout: 20000 })
  check(true, 'A deleted a smile and B saw it disappear')
  await A.screenshot({ path: `${DIR}/s8_admin_after_delete.png` })

  // A rotates the join link; B's old key stops working.
  await A.locator('#admin-rotate').click()
  await A.waitForFunction(old => share.join !== old, bKey, { timeout: 10000 })
  check(await status(B, `/boxes/${boxId}/smiles`, { headers: { 'X-Box-Key': bKey } }) === 403, 'old join link is 403 after rotation')
  await B.waitForFunction(() => share === null, null, { timeout: 20000 })
  check(/link has changed/.test(await B.textContent('#smile-note')), 'B is told the link changed')
  const newLink = await A.evaluate(() => joinLink())
  check(newLink !== joinLink, 'A has a new join link')

  // A deletes the box; its owner key then gets 403.
  const ownerKey = await A.evaluate(() => share.owner)
  await A.locator('#admin-delete-box').click()
  await A.waitForFunction(() => share === null, null, { timeout: 10000 })
  check(await status(A, `/boxes/${boxId}/smiles`, { headers: { 'X-Box-Key': ownerKey } }) === 403, 'deleted box is gone (403)')

  const errors = [...A.errors, ...B.errors]
  check(errors.length === 0, `no page errors${errors.length ? ': ' + errors.join(' | ') : ''}`)
  await browser.close()
  console.log(failures ? `${failures} FAILED` : 'ALL PASSED')
  process.exit(failures ? 1 : 0)
})().catch(async e => {
  console.error('ERROR', e.message.split('\n')[0])
  if (cleanup) {
    // Don't leave a test box (and a test face) on the live server for 30 days.
    const r = await fetch(`${API}/boxes/${cleanup.boxId}`, { method: 'DELETE', headers: { 'X-Box-Key': cleanup.ownerKey } }).catch(() => null)
    console.error('cleanup: deleted the test box:', r ? r.status : 'request failed')
  }
  process.exit(2)
})
