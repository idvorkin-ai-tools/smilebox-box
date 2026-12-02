// Usage counts (Umami) never see a box id or key. Self-contained: the page is served from this
// checkout through Playwright routes, the box server and Umami's gateway are stubbed, nothing leaves.
// usage: NODE_PATH=<dir with playwright>/node_modules node tests/umami_browser.cjs
const { chromium } = require('playwright')
const fs = require('fs')
const path = require('path')
const ROOT = path.resolve(__dirname, '..')
const ORIGIN = 'https://smilebox.test'
const API = 'https://idvorkin--smilebox.us-east.modal.run'
const GATEWAY = 'https://gateway.umami.is'
const BOX = 'AbCdEfGhIjKlMnOp'
const KEY = 'secret-join-key-xyz'
const OWNER = 'secret-owner-key-xyz'
let failures = 0
const check = (ok, msg) => { console.log((ok ? 'PASS ' : 'FAIL ') + msg); if (!ok) failures++ }

const html = fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8')
const ID_LINE = /const UMAMI_WEBSITE_ID = '[^']*'/
const HOST_LINE = /const UMAMI_HOST = '[^']*'/
if (!ID_LINE.test(html) || !HOST_LINE.test(html)) throw new Error('UMAMI_WEBSITE_ID / UMAMI_HOST line not found in index.html')
const SELF_HOST = 'https://umami.selfhost.test'

async function open(browser, websiteId, url, host = '') {
  const ctx = await browser.newContext()
  const page = await ctx.newPage()
  const sent = [] // bodies posted to Umami
  const requested = []
  page.on('request', r => requested.push(r.url()))
  await page.route(`${ORIGIN}/**`, route => {
    const p = new URL(route.request().url()).pathname
    if (p === '/' || p === '/index.html') {
      return route.fulfill({ contentType: 'text/html', body: html.replace(ID_LINE, `const UMAMI_WEBSITE_ID = '${websiteId}'`).replace(HOST_LINE, `const UMAMI_HOST = '${host}'`) })
    }
    const file = path.join(ROOT, p)
    if (file.startsWith(ROOT) && fs.existsSync(file)) return route.fulfill({ path: file })
    return route.fulfill({ status: 404, body: '' })
  })
  await page.route(`${API}/**`, route => route.fulfill({ contentType: 'application/json', body: JSON.stringify({ role: 'member', smiles: [], settings: {} }) }))
  await page.route(new RegExp(`^(${GATEWAY}|${SELF_HOST})/`), route => {
    sent.push(route.request().postData() || '')
    sent.urls = [...(sent.urls || []), route.request().url()]
    return route.fulfill({ contentType: 'application/json', body: '{}' })
  })
  await page.route(/googleapis|github\.com|jsdelivr|fonts\./, route => route.abort())
  await page.goto(url)
  return { page, sent, requested, ctx }
}

;(async () => {
  const browser = await chromium.launch()
  const link = `${ORIGIN}/?box=${BOX}#k=${KEY}&owner=${OWNER}`

  {
    const { page, requested, ctx } = await open(browser, '', link)
    await page.waitForTimeout(1500)
    check(!requested.some(u => /umami/.test(u)), 'UMAMI_WEBSITE_ID empty: no umami script and nothing sent to Umami')
    check(await page.evaluate(() => !document.querySelector('script[src*="umami"]') && !window.umami), 'UMAMI_WEBSITE_ID empty: window.umami undefined')
    await ctx.close()
  }

  {
    const { page, sent, requested, ctx } = await open(browser, 'test-website-id', link)
    await page.waitForFunction(() => window.umami, null, { timeout: 10000 })
    await page.waitForTimeout(800) // the pageview
    await page.evaluate(() => {
      track('smile', 'shared')
      window.umami.track('smile', { box: 'AbCdEfGhIjKlMnOp', id: 'AbCdEfGhIjKlMnOp' }) // a careless call
      window.umami.track('something_else', { k: 'secret-join-key-xyz' })
    })
    await page.waitForTimeout(800)
    check(requested.some(u => u === `${ORIGIN}/vendor/umami.js`), 'UMAMI_WEBSITE_ID set: vendor/umami.js loaded')
    const payloads = sent.map(b => JSON.parse(b).payload)
    const pageview = payloads.find(p => !p.name)
    check(pageview && pageview.url === '/', `pageview url is the bare path (${pageview && pageview.url})`)
    check(payloads.every(p => !/[?#]/.test(p.url || '') && !/[?#]/.test(p.referrer || '')), 'no payload url or referrer carries a query or fragment')
    const all = sent.join('\n')
    check(![BOX, KEY, OWNER, 'secret'].some(s => all.includes(s)), 'no box id or key anywhere in what Umami got')
    const events = payloads.filter(p => p.name)
    check(events.length === 2 && events.every(e => e.name === 'smile'), `only allowed events are sent (${events.map(e => e.name).join(', ')})`)
    check(JSON.stringify(events[0].data) === '{"box":"shared"}', 'smile event carries box kind only')
    check(events[1] && events[1].data === undefined, 'a non-kind box prop is dropped')
    await ctx.close()
  }

  // The real Join button on a private box's link sends join with box=private.
  {
    const { page, sent, ctx } = await open(browser, 'test-website-id', `${ORIGIN}/?box=${BOX}#k=${KEY}`)
    await page.waitForFunction(() => window.umami, null, { timeout: 10000 })
    await page.locator('#join-btn').waitFor({ state: 'visible', timeout: 10000 })
    await page.locator('#join-btn').click()
    await page.waitForTimeout(800)
    const join = sent.map(b => JSON.parse(b).payload).find(p => p.name === 'join')
    check(join && JSON.stringify(join.data) === '{"box":"private"}', `Join button sends join with box=private (${join && JSON.stringify(join.data)})`)
    check(![BOX, KEY].some(s => sent.join('\n').includes(s)), 'join: no box id or key in what Umami got')
    await ctx.close()
  }

  // The on-device box (?local=1) keeps a smile without telling Umami: "nothing uploaded" stays true.
  {
    const { page, sent, ctx } = await open(browser, 'test-website-id', `${ORIGIN}/?local=1`)
    await page.waitForFunction(() => window.umami, null, { timeout: 10000 })
    await page.waitForTimeout(800) // the pageview
    const before = await page.evaluate(() => mine.length)
    await page.evaluate(async () => {
      const c = document.createElement('canvas')
      c.width = c.height = 8
      window.grabSmile = () => new Promise(r => c.toBlob(r, 'image/jpeg')) // no camera in this test
      await captureSmile()
    })
    await page.waitForTimeout(800)
    check((await page.evaluate(() => mine.length)) === before + 1, 'local box: the smile was kept on the device')
    const names = sent.map(b => JSON.parse(b).payload.name).filter(Boolean)
    check(!names.includes('smile'), `local box: no smile event sent (${names.join(', ') || 'none'})`)
    await ctx.close()
  }

  // UMAMI_HOST set: the same vendored script posts to the self-hosted Umami instead.
  {
    const { page, sent, ctx } = await open(browser, 'test-website-id', `${ORIGIN}/?box=${BOX}#k=${KEY}`, SELF_HOST)
    await page.waitForFunction(() => window.umami, null, { timeout: 10000 })
    await page.waitForTimeout(800)
    const urls = sent.urls || []
    check(urls.length > 0 && urls.every(u => u === `${SELF_HOST}/api/send`), `UMAMI_HOST set: counts go to <host>/api/send (${urls.join(', ')})`)
    check(![BOX, KEY].some(s => sent.join('\n').includes(s)), 'self-hosted: no box id or key in what Umami got')
    await ctx.close()
  }

  await browser.close()
  console.log(failures ? `${failures} FAILED` : 'all passed')
  process.exit(failures ? 1 : 0)
})().catch(e => { console.error(e); process.exit(1) })
