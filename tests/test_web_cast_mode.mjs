/**
 * Cast receiver page tests (CONTRACT.md §13).
 *
 * Same plain-Node vm harness as tests/test_page_gate_and_catalog.mjs: the page
 * script is booted against stubbed DOM/WebGL/AudioContext/WebSocket surfaces
 * and driven through window.__aura.
 *
 * Covered:
 *   1. /c/<code> reads the code from the path as its token, marks the page
 *      aura-cast, and opens the stream with the code (never the desktop token);
 *   2. cast mode paints at full strength (the opacity setting exists to keep
 *      chat readable; a TV has no chat) and applies no scrim;
 *   3. cast mode binds no controls and POSTs nothing — a TV is a viewer;
 *   4. a screen without WebGL 2 gets a TV-appropriate message instead of the
 *      app's "accent-only fallback" wording, and the page still reports
 *      fallbackActive so the screen is never silently black.
 *
 * Run: node --test tests/test_web_cast_mode.mjs
 */

import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import vm from 'node:vm'
import { fileURLToPath } from 'node:url'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const ROOT = path.resolve(HERE, '..')
const AURA_JS = path.join(ROOT, 'web', 'aura.js')
const TOKEN = 'desktop-token-0123456789'
const CODE = 'ABCD2EFG'

const results = []
let failed = 0

async function record(name, fn) {
  try {
    await fn()
    results.push(`PASS ${name}`)
  } catch (error) {
    failed += 1
    results.push(`FAIL ${name}: ${error && error.message ? error.message : error}`)
  }
}

const CATALOG_NAMES = JSON.parse(
  fs.readFileSync(path.join(ROOT, 'web', 'presets.json'), 'utf8')
).presets.map(p => p.name)
const VENDOR_PRESETS = Object.fromEntries(CATALOG_NAMES.map(n => [n, { name: n }]))

function makeStyle() {
  const props = Object.create(null)
  return {
    setProperty(k, v) { props[k] = String(v) },
    getPropertyValue(k) { return props[k] === undefined ? '' : props[k] },
    removeProperty(k) { delete props[k] }
  }
}

function makeElement(id, tag, gl) {
  const listeners = Object.create(null)
  const el = {
    id,
    tagName: (tag || 'div').toUpperCase(),
    style: makeStyle(),
    dataset: Object.create(null),
    attrs: Object.create(null),
    classes: new Set(),
    hidden: false,
    textContent: '',
    value: '',
    disabled: false,
    width: 0,
    height: 0,
    listeners,
    classList: {
      add: c => el.classes.add(c),
      remove: c => el.classes.delete(c),
      contains: c => el.classes.has(c)
    },
    setAttribute(k, v) { el.attrs[k] = String(v) },
    getAttribute(k) { return el.attrs[k] === undefined ? null : el.attrs[k] },
    addEventListener(type, fn) { (listeners[type] || (listeners[type] = [])).push(fn) },
    removeEventListener(type, fn) {
      const list = listeners[type]
      if (!list) return
      const i = list.indexOf(fn)
      if (i !== -1) list.splice(i, 1)
    },
    dispatch(type, event) {
      for (const fn of (listeners[type] || []).slice()) fn(event || { type })
    },
    getBoundingClientRect: () => ({ width: 1280, height: 720, left: 0, top: 0, right: 1280, bottom: 720 }),
    querySelector: () => makeElement(id + '-label', 'span', gl),
    getContext: () => gl
  }
  return el
}

function makeGl() {
  return {
    COLOR_BUFFER_BIT: 16384,
    RGBA: 6408,
    UNSIGNED_BYTE: 5121,
    drawingBufferWidth: 1280,
    drawingBufferHeight: 720,
    clearColor() {},
    clear() {},
    readPixels() {},
    getExtension(name) {
      return name === 'WEBGL_debug_renderer_info' ? { UNMASKED_RENDERER_WEBGL: 37445 } : null
    },
    getParameter() { return 'Adreno (TM) 506' }
  }
}

function makeParam(value) {
  return {
    value,
    cancelScheduledValues() {},
    setValueAtTime(v) { this.value = v },
    linearRampToValueAtTime(v) { this.value = v }
  }
}

function makeAudioContextClass(noWorklet) {
  return class FakeAudioContext {
    constructor() {
      this.sampleRate = 48000
      this.currentTime = 0
      this.state = 'running'
      this.destination = { connect() {} }
      // Plain-http cast pages are not a secure context: audioWorklet is undefined.
      if (!noWorklet) this.audioWorklet = { addModule: async () => {} }
    }
    createGain() { return { gain: makeParam(1), connect() {}, disconnect() {} } }
    createBiquadFilter() {
      return { type: 'lowpass', frequency: makeParam(0), Q: makeParam(0), connect() {} }
    }
    createOscillator() { return { type: 'sine', frequency: makeParam(0), connect() {}, start() {} } }
    createBufferSource() { return { buffer: null, loop: false, connect() {}, start() {} } }
    createBuffer(channels, length) {
      return { getChannelData: () => new Float64Array(length) }
    }
    resume() { this.state = 'running'; return Promise.resolve() }
    addEventListener() {}
  }
}

async function loadPage(opts = {}) {
  const clock = { now: 0, seq: 0, timers: new Map() }
  const setTimer = (fn, ms, repeat) => {
    const id = ++clock.seq
    clock.timers.set(id, { fn, due: clock.now + Math.max(0, ms || 0), repeat: repeat || 0 })
    return id
  }
  const advance = ms => {
    const end = clock.now + ms
    for (;;) {
      let next = null
      for (const [id, t] of clock.timers) {
        if (t.due <= end && (!next || t.due < next[1].due)) next = [id, t]
      }
      if (!next) break
      clock.now = Math.max(clock.now, next[1].due)
      if (next[1].repeat) next[1].due = clock.now + next[1].repeat
      else clock.timers.delete(next[0])
      next[1].fn()
    }
    clock.now = end
  }

  const gl = makeGl()
  const els = new Map()
  const element = id => {
    if (!els.has(id)) els.set(id, makeElement(id, 'div', gl))
    return els.get(id)
  }

  const sockets = []
  const fetches = []
  let configCall = 0
  const sandbox = {
    console: { warn() {}, log() {}, error() {} },
    URLSearchParams,
    AbortController,
    performance: { now: () => clock.now },
    setTimeout: (fn, ms) => setTimer(fn, ms, 0),
    clearTimeout: id => clock.timers.delete(id),
    setInterval: (fn, ms) => setTimer(fn, ms, Math.max(1, ms || 1)),
    clearInterval: id => clock.timers.delete(id),
    requestAnimationFrame: fn => setTimer(fn, 16, 0),
    cancelAnimationFrame: id => clock.timers.delete(id),
    addEventListener() {},
    removeEventListener() {},
    matchMedia: () => ({ matches: false, addEventListener() {} }),
    AudioContext: makeAudioContextClass(opts.noWorklet),
    AudioWorkletNode: class FakeWorkletNode {
      constructor() { this.port = { onmessage: null, postMessage() {} } }
      connect() {}
      disconnect() {}
    },
    WebSocket: class FakeWebSocket {
      constructor(url) {
        this.url = url
        this.readyState = 0
        this.binaryType = ''
        this.bufferedAmount = 0
        sockets.push(this)
      }
      close() { this.readyState = 3 }
    },
    document: {
      readyState: 'complete',
      hidden: false,
      documentElement: makeElement('html', 'html', gl),
      body: makeElement('body', 'body', gl),
      getElementById: id => (els.has(id) ? els.get(id) : (els.set(id, makeElement(id, 'div', gl)), els.get(id))),
      createElement: tag => makeElement('created-' + tag, tag, gl),
      addEventListener() {}
    },
    fetch: async (url, init) => {
      const route = String(url)
      fetches.push({
        url: route,
        method: (init && init.method) || 'GET',
        auth: (init && init.headers && (init.headers.Authorization || init.headers.authorization)) || ''
      })
      if (route.indexOf('/api/config') !== -1) {
        const over = opts.configs
          ? (opts.configs[Math.min(configCall, opts.configs.length - 1)] || {})
          : (opts.config || {})
        configCall += 1
        return {
          ok: true, status: 200,
          json: async () => Object.assign({
            enabled: true, intensity: 0.6, opacity: 0.25, behavior: 'balanced',
            motion: 'music', mood_reactive: true, accent_pulse: false,
            auto_preset: true, reduced_motion: false, capture: 'pulseaudio'
          }, over)
        }
      }
      if (route.indexOf('/api/state') !== -1) {
        return { ok: true, status: 200, json: async () => Object.assign({ enabled: true, intensity: 0.6, mood: 'idle' }, opts.state || {}) }
      }
      if (route.indexOf('/healthz') !== -1) {
        return { ok: true, status: 200, json: async () => ({ ok: true, capture: 'pulseaudio', rate: 48000 }) }
      }
      if (route.indexOf('/api/presets') !== -1) {
        return { ok: true, status: 200, json: async () => ({ presets: CATALOG_NAMES.map(n => ({ name: n, family: 'organic', strobe: false })) }) }
      }
      return { ok: true, status: 200, json: async () => ({ ok: true }) }
    }
  }
  sandbox.globalThis = sandbox
  sandbox.window = sandbox
  const context = vm.createContext(sandbox)

  sandbox.location = {
    search: opts.search !== undefined ? opts.search : '?token=' + TOKEN,
    pathname: opts.path || '/',
    protocol: 'http:',
    host: opts.host || '192.168.4.25:8799'
  }
  vm.runInContext(
    'window.butterchurn = { createVisualizer: function (ctx, canvas, opts) { ' +
    'window.__vizCalls = window.__vizCalls || []; ' +
    'return { loadPreset: function (p, blend) { window.__vizCalls.push([p && p.name, blend]); }, ' +
    'setRendererSize: function () {}, connectAudio: function () {}, render: function () { window.__renders = (window.__renders || 0) + 1; } }; } };' + String.fromCharCode(10) +
    'window.butterchurnPresets = { getPresets: function () { return window.__vendorPresets; } };',
    context
  )
  sandbox.__vendorPresets = VENDOR_PRESETS
  vm.runInContext(fs.readFileSync(AURA_JS, 'utf8'), context, { filename: 'web/aura.js' })

  for (let i = 0; i < 12; i += 1) await new Promise(resolve => setImmediate(resolve))

  const ArrayBufferIn = vm.runInContext('ArrayBuffer', context)
  const DataViewIn = vm.runInContext('DataView', context)
  const page = {
    sandbox,
    clock,
    advance,
    els,
    sockets,
    fetches,
    snap: () => sandbox.window.__aura.snapshot(),
    vizCalls: () => vm.runInContext('window.__vizCalls || []', context),
    sendPcm(fields = {}) {
      const ws = sockets[sockets.length - 1]
      assert.ok(ws, 'the page never opened a stream socket')
      const count = fields.count || 480
      const buf = new ArrayBufferIn(32 + count * 4)
      const dv = new DataViewIn(buf)
      const magic = [0x41, 0x55, 0x52, 0x41]
      for (let i = 0; i < 4; i += 1) dv.setUint8(i, magic[i])
      dv.setUint8(4, 1)
      dv.setUint8(5, fields.silence ? 1 : 0)
      dv.setUint16(6, 32, true)
      dv.setBigUint64(8, BigInt(fields.seq === undefined ? 7 : fields.seq), true)
      dv.setBigUint64(16, BigInt(clock.now), true)
      dv.setUint32(24, fields.rate === undefined ? 48000 : fields.rate, true)
      dv.setUint32(28, count, true)
      for (let i = 0; i < count; i += 1) dv.setFloat32(32 + i * 4, Math.sin(i / 9) * 0.4, true)
      ws.onmessage({ data: buf })
    },
    openSocket() {
      const ws = sockets[sockets.length - 1]
      assert.ok(ws, 'the page never opened a stream socket')
      ws.readyState = 1
      ws.onopen({})
    },
    aura: sandbox.window.__aura
  }
  return page
}

const flush = async () => {
  for (let i = 0; i < 6; i += 1) await new Promise(resolve => setImmediate(resolve))
}

await record('a cast page takes its token from /c/<code> and marks itself aura-cast', async () => {
  const page = await loadPage({ path: '/c/' + CODE, search: '', host: '192.168.4.25:8799' })
  const snap = page.snap()
  assert.equal(snap.cast, true)
  assert.equal(snap.fallbackActive, false, 'healthy cast page must not fall back: ' + snap.message)
  assert.equal(page.sandbox.document.documentElement.classes.has('aura-cast'), true)
  assert.equal(page.sandbox.document.body.classes.has('aura-cast'), true)
  // Every data request carries the cast code, not the desktop token.
  const config = page.fetches.find(f => f.url.indexOf('/api/config') !== -1)
  assert.ok(config, 'no /api/config request')
  assert.equal(config.auth, 'Bearer ' + CODE)
  assert.equal(page.fetches.some(f => f.url.indexOf('token=' + TOKEN) !== -1), false)
  const ws = page.sockets[page.sockets.length - 1]
  assert.ok(ws, 'no stream socket')
  assert.equal(ws.url, 'ws://192.168.4.25:8799/api/stream?token=' + CODE)
})

await record('a trailing slash on the cast URL still resolves the code', async () => {
  const page = await loadPage({ path: '/c/' + CODE + '/', search: '' })
  assert.equal(page.snap().cast, true)
  assert.equal(page.sockets[page.sockets.length - 1].url.endsWith('token=' + CODE), true)
})

await record('a cast page paints at full strength regardless of the saved opacity', async () => {
  const page = await loadPage({ path: '/c/' + CODE, search: '', config: { opacity: 0.25 } })
  page.openSocket()
  page.aura.setMotionUI('music')
  page.sendPcm({ seq: 3 })
  const snap = page.snap()
  assert.equal(snap.cast, true)
  assert.equal(snap.silent, false, 'audio present, the gate must be open')
  assert.equal(snap.opacity, 0.25, 'the saved setting is still reported as-is')
  assert.equal(snap.canvasOpacity, '1', 'cast mode must not dim the TV visual')
  assert.equal(snap.scrimOpacity, '0', 'cast mode must not grade the picture with a scrim')
})

await record('a normal page keeps its opacity and scrim (cast mode changed nothing there)', async () => {
  const page = await loadPage({ path: '/', search: '?token=' + TOKEN, config: { opacity: 0.25 } })
  page.openSocket()
  page.aura.setMotionUI('music')
  page.sendPcm({ seq: 3 })
  const snap = page.snap()
  assert.equal(snap.cast, false)
  assert.equal(snap.canvasOpacity, '0.25')
  assert.equal(Number(snap.scrimOpacity) > 0, true)
  const config = page.fetches.find(f => f.url.indexOf('/api/config') !== -1)
  assert.equal(config.auth, 'Bearer ' + TOKEN)
  assert.equal(page.sandbox.document.documentElement.classes.has('aura-cast'), false)
})

await record('a cast page binds no controls and never POSTs', async () => {
  const page = await loadPage({ path: '/c/' + CODE, search: '' })
  const toggle = page.els.get('aura-toggle')
  assert.ok(toggle, 'the toggle element exists in the DOM')
  assert.equal(toggle.listeners.click, undefined, 'cast mode bound a click handler to a hidden control')
  const slider = page.els.get('aura-intensity')
  assert.ok(slider)
  assert.equal(slider.listeners.input, undefined, 'cast mode bound a slider handler')
  // Even if something drove the visible-looking controls, nothing may POST.
  toggle.dispatch('click')
  slider.dispatch('input')
  page.aura.setEnabledUI(false)
  await flush()
  assert.equal(page.fetches.some(f => f.method === 'POST'), false, 'cast page POSTed: ' +
    JSON.stringify(page.fetches.filter(f => f.method === 'POST')))
})

await record('a screen without WebGL 2 shows a TV-appropriate message', async () => {
  const page = await loadPage({ path: '/c/' + CODE, search: '?no-webgl=1' })
  const snap = page.snap()
  assert.equal(snap.cast, true)
  assert.equal(snap.fallbackActive, true, 'no WebGL 2 must be a hard blocker on a TV')
  assert.equal(snap.fallbackReasons.includes('webgl'), true)
  assert.equal(snap.message, 'This screen can’t run Aura — WebGL 2 is required.')
  assert.equal(snap.messageTone, 'warn')
})

await record('a non-cast page keeps the original WebGL 2 fallback wording', async () => {
  const page = await loadPage({ path: '/', search: '?token=' + TOKEN + '&no-webgl=1' })
  const snap = page.snap()
  assert.equal(snap.cast, false)
  assert.equal(snap.fallbackActive, true)
  assert.match(snap.message, /WebGL 2 is unavailable here/)
})

await record('a cast page with no host audio says so instead of accent-only', async () => {
  const page = await loadPage({ path: '/c/' + CODE, search: '', config: { capture: 'none' } })
  const snap = page.snap()
  assert.equal(snap.cast, true)
  assert.equal(snap.fallbackReasons.includes('capture'), true)
  assert.equal(snap.message, 'No system audio is available on the host — nothing to visualize.')
  assert.doesNotMatch(snap.message, /accent-only/)
})

await record('a cast page with no AudioWorklet (plain http LAN) still starts the visualizer', async () => {
  const page = await loadPage({
    path: '/c/' + CODE,
    search: '',
    config: { capture: 'pulseaudio' },
    noWorklet: true
  })
  const snap = page.snap()
  assert.equal(snap.cast, true)
  assert.equal(snap.fallbackReasons.includes('audio'), false)
  assert.equal(snap.fallbackActive, false)
  assert.equal(page.fetches.some(f => f.url === '/presets.json'), true)
  page.sendPcm()
  page.advance(100)
  assert.ok(snap.frames >= 0)
})

await record('a cast page that loads while capture is paused clears the notice once capture resumes', async () => {
  const page = await loadPage({
    path: '/c/' + CODE,
    search: '',
    configs: [{ capture: 'none', motion: 'both' }, { capture: 'pulseaudio', motion: 'both' }]
  })
  let snap = page.snap()
  assert.equal(snap.message, 'System audio loopback is unavailable — ambient visuals continue; music reactivity is off.')
  assert.equal(snap.fallbackActive, false)
  page.advance(1200)
  for (let i = 0; i < 8; i += 1) await new Promise(resolve => setImmediate(resolve))
  snap = page.snap()
  assert.equal(snap.capture, 'pulseaudio')
  assert.equal(/loopback is unavailable/.test(String(snap.message)), false)
})

await record('a cast page shows the off message when Aura is paused on the host', async () => {
  const page = await loadPage({
    path: '/c/' + CODE, search: '',
    config: { enabled: false }, state: { enabled: false }
  })
  const snap = page.snap()
  assert.equal(snap.enabled, false)
  assert.equal(snap.message, 'Aura is off — the visualizer is paused.')
})

console.log(results.join('\n'))
console.log(`\n${results.length - failed} passed, ${failed} failed`)
if (failed > 0) process.exitCode = 1
