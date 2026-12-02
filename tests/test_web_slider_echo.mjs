/**
 * Regression test: a server echo that lands between letting go of a slider and
 * the debounced POST must not snap the slider back, and must not make the page
 * save the old value. Seen on CI as "slider state; last=0.6" with the page
 * posting intensity 0.6 after the user chose 0.25.
 *
 * Run: node tests/test_web_slider_echo.mjs
 */

import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import vm from 'node:vm'
import { fileURLToPath } from 'node:url'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const SOURCE = fs.readFileSync(path.join(HERE, '..', 'web', 'aura.js'), 'utf8')

function slider() {
  const handlers = {}
  return {
    value: '60',
    disabled: false,
    style: {},
    setAttribute() {},
    addEventListener(type, fn) { (handlers[type] ||= []).push(fn) },
    fire(type) { for (const fn of handlers[type] || []) fn({ type }) }
  }
}

function freshAura() {
  const timers = []
  const posts = []
  const sandbox = {
    location: { search: '?token=test-token' },
    URLSearchParams,
    document: {
      readyState: 'loading',
      documentElement: { classList: { add() {}, remove() {}, toggle() {} }, style: { setProperty() {} } },
      body: { classList: { add() {}, remove() {}, toggle() {} } },
      addEventListener() {},
      getElementById() { return null }
    },
    window: { addEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }) },
    performance: { now: () => 0 },
    console,
    setTimeout: (fn) => { timers.push(fn); return timers.length },
    clearTimeout: (id) => { if (id) timers[id - 1] = null },
    setInterval: () => 0,
    clearInterval: () => {},
    AbortController,
    fetch: async (url, init) => {
      if (init && init.method === 'POST') posts.push(JSON.parse(init.body))
      return { ok: true, status: 200, json: async () => ({ ok: true }) }
    },
    requestAnimationFrame: () => 0,
    cancelAnimationFrame: () => {}
  }
  vm.runInNewContext(SOURCE, sandbox, { filename: 'web/aura.js' })
  const aura = sandbox.window.__aura
  const runTimers = () => {
    const due = timers.splice(0)
    for (const fn of due) if (fn) fn()
  }
  return { aura, posts, runTimers }
}

const flush = () => new Promise((resolve) => setImmediate(resolve))

let failed = 0
async function check(name, fn) {
  try { await fn(); console.log(`PASS ${name}`) } catch (e) { failed += 1; console.log(`FAIL ${name}: ${e.message}`) }
}

for (const [key, domKey, snapKey] of [['intensity', 'slider', 'userIntensity'], ['opacity', 'opacity', 'opacity']]) {
  await check(`${key}: a stale server echo before the POST does not undo the user's choice`, async () => {
    const { aura, posts, runTimers } = freshAura()
    const el = slider()
    aura._dom[domKey] = el
    aura._bindControls()
    el.value = '25'
    el.fire('input')
    el.fire('change')
    aura._applyConfig({ [key]: 0.6 }) // the server still holds the old value
    runTimers()
    await flush()
    const sent = posts.filter((p) => key in p).map((p) => p[key])
    assert.deepEqual(sent, [0.25], `posted ${JSON.stringify(sent)}`)
    assert.equal(aura.snapshot()[snapKey], 0.25, `${snapKey} snapped back to ${aura.snapshot()[snapKey]}`)
  })

  await check(`${key}: once the POST is answered, the server value applies again`, async () => {
    const { aura, posts, runTimers } = freshAura()
    const el = slider()
    aura._dom[domKey] = el
    aura._bindControls()
    el.value = '25'
    el.fire('input')
    el.fire('change')
    runTimers()
    await flush()
    await flush()
    assert.equal(posts.length, 1)
    aura._applyConfig({ [key]: 0.4 }) // a later change from desktop settings or aura_control
    assert.equal(aura.snapshot()[snapKey], 0.4)
  })
}

if (failed) { console.log(`${failed} failed`); process.exit(1) }
