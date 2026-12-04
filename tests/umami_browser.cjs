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

  // The perf summary: one event a visit, whitelisted fields only, nothing per frame.
  {
    const { page, sent, ctx } = await open(browser, 'test-website-id', `${ORIGIN}/?box=${BOX}#k=${KEY}`)
    await page.waitForFunction(() => window.umami, null, { timeout: 10000 })
    await page.locator('#join-btn').click({ timeout: 10000 }) // in the shared box, as a guest would be
    await page.waitForFunction(() => share !== null, null, { timeout: 10000 })
    await page.waitForTimeout(800) // the pageview and join
    const before = sent.length
    await page.evaluate(() => {
      for (let i = 0; i < 300; i++) perfFrame(10 + (i % 10), 1000 + i * 33.3) // 300 frames at ~30 FPS, 10-19 ms
      perf.modelMs = 1234
      perfSmile(1000 + 90 * 33.3)
    })
    await page.waitForTimeout(500)
    check(sent.length === before, 'perf: frames send nothing by themselves')
    await page.evaluate(() => {
      sendPerf()
      sendPerf() // a second call (or pagehide after the timer) sends nothing more
      window.umami.track('perf', { fps: 30, box: 'AbCdEfGhIjKlMnOp', ua: navigator.userAgent, p50_ms: 1.5, k: 'secret-join-key-xyz' })
    })
    await page.waitForTimeout(800)
    const perfs = sent.map(b => JSON.parse(b).payload).filter(p => p.name === 'perf')
    check(perfs.length === 2, `perf: one summary, plus the careless call (${perfs.length})`)
    const d = (perfs[0] && perfs[0].data) || {}
    const allowed = ['ua', 'device', 'cores', 'delegate', 'frames', 'fps', 'p50_ms', 'p90_ms', 'model_ms', 'smile_ms']
    check(Object.keys(d).every(f => allowed.includes(f)), `perf: only allowed fields (${Object.keys(d).join(', ')})`)
    check(d.frames === 300 && d.fps === 30 && d.p50_ms === 15 && d.p90_ms === 19, `perf: frames, FPS and percentiles (${JSON.stringify(d)})`)
    check(d.model_ms === 1200 && d.smile_ms === 3000, `perf: model and first-smile times, rounded to 100 ms (${d.model_ms}, ${d.smile_ms})`)
    check(['chrome', 'safari', 'firefox', 'edge', 'samsung', 'other'].includes(d.ua) && ['mobile', 'desktop'].includes(d.device), 'perf: device class is a family and a form factor')
    check(JSON.stringify(perfs[1] && perfs[1].data) === '{"fps":30}', `perf: a careless call keeps only valid fields (${JSON.stringify(perfs[1] && perfs[1].data)})`)
    check(![BOX, KEY, OWNER, 'secret', 'Mozilla'].some(s => sent.join('\n').includes(s)), 'perf: no box id, key or user agent string in what Umami got')
    await ctx.close()
  }

  // The on-device box's summary leaves out the first-smile time.
  {
    const { page, sent, ctx } = await open(browser, 'test-website-id', `${ORIGIN}/?local=1`)
    await page.waitForFunction(() => window.umami, null, { timeout: 10000 })
    await page.waitForTimeout(800)
    await page.evaluate(() => {
      for (let i = 0; i < 30; i++) perfFrame(20, i * 50)
      perfSmile(500)
      sendPerf()
    })
    await page.waitForTimeout(800)
    const p = sent.map(b => JSON.parse(b).payload).find(x => x.name === 'perf')
    check(p && p.data.fps === 20 && !('smile_ms' in p.data), `local box: perf sent without smile_ms (${p && JSON.stringify(p.data)})`)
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

  // The frame sample: one post a visit to the Smilebox server, as text/plain (no preflight), the
  // summary plus the frames above the P90 and 3 each around the P50 and P10, nothing else.
  for (const dnt of [false, true]) {
    const { page, ctx } = await open(browser, 'test-website-id', `${ORIGIN}/?box=${BOX}#k=${KEY}`)
    const posts = []
    await page.route(`${API}/telemetry/frames`, route => {
      posts.push({ body: route.request().postData() || '', type: route.request().headers()['content-type'] || '' })
      return route.fulfill({ status: 204, body: '' })
    })
    if (dnt) await page.evaluate(() => Object.defineProperty(navigator, 'doNotTrack', { get: () => '1' }))
    await page.locator('#join-btn').click({ timeout: 10000 })
    await page.waitForFunction(() => share !== null, null, { timeout: 10000 })
    await page.evaluate(() => {
      // 100 frames at ~30 FPS taking 10-19 ms, with 5 slow ones (100-140 ms) at frames 20, 40, ... 100
      let t = 1000
      for (let i = 0; i < 105; i++) {
        const ms = i % 21 === 20 ? 100 + 10 * Math.floor(i / 21) : 10 + (i % 10)
        t += 33.3
        perfFrame(ms, t)
      }
      perfSmile(2000)
      sendPerf()
      sendPerf()
    })
    await page.waitForTimeout(500)
    if (dnt) {
      check(posts.length === 0, `frames: Do Not Track sends no frame sample (${posts.length})`)
      await ctx.close()
      continue
    }
    check(posts.length === 1, `frames: one post a visit (${posts.length})`)
    const post = posts[0] || { body: '{}', type: '' }
    check(post.type.startsWith('text/plain'), `frames: sent as text/plain, so no preflight (${post.type})`)
    const d = JSON.parse(post.body)
    const allowed = ['ua', 'device', 'cores', 'delegate', 'frames', 'fps', 'p10_ms', 'p50_ms', 'p90_ms', 'model_ms', 'wall_ms', 'samples']
    check(Object.keys(d).every(f => allowed.includes(f)) && !('smile_ms' in d), `frames: only allowed fields (${Object.keys(d).join(', ')})`)
    check(d.frames === 105 && d.p10_ms === 11 && d.p50_ms === 15 && d.p90_ms === 19, `frames: count and percentiles (${JSON.stringify({ ...d, samples: undefined })})`)
    const kinds = s => d.samples.filter(x => x.sample === s)
    const slow = kinds('slow')
    check(slow.length === 5 && slow.every(x => x.ms >= 100), `frames: every frame above the P90 (${JSON.stringify(slow)})`)
    check(kinds('p50').length === 3 && kinds('p50').every(x => x.ms >= 14 && x.ms <= 16), `frames: 3 around the P50 (${JSON.stringify(kinds('p50'))})`)
    check(kinds('p10').length === 3 && kinds('p10').every(x => x.ms >= 10 && x.ms <= 12), `frames: 3 around the P10 (${JSON.stringify(kinds('p10'))})`)
    // Frame 20 began 20 frames (666 ms) after frame 0 started, less its own time plus frame 0's.
    const first = slow.find(x => x.ms === 100)
    check(first && Math.abs(first.at_ms - Math.round(20 * 33.3 - 100 + 10)) <= 1, `frames: offsets from the first frame (${first && first.at_ms})`)
    check(d.samples.every(x => Object.keys(x).sort().join() === 'at_ms,ms,sample'), 'frames: a sample is only its kind, offset and time')
    check(![BOX, KEY, 'Mozilla'].some(s => post.body.includes(s)), 'frames: no box id, key or user agent string')
    await ctx.close()
  }

  await browser.close()
  console.log(failures ? `${failures} FAILED` : 'all passed')
  process.exit(failures ? 1 : 0)
})().catch(e => { console.error(e); process.exit(1) })
