/**
 * Browser-side capture: the page must offer a Share-audio button that feeds
 * getDisplayMedia samples into the same feedPcm() path as server PCM, gate
 * server frames out while sharing, and never route captured audio to the
 * speakers. Static checks — the picker itself needs a real Chrome + HTTPS.
 *
 * Run: node tests/test_browser_capture.mjs
 */

import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const ROOT = path.resolve(HERE, '..')
const PAGE = fs.readFileSync(path.join(ROOT, 'web', 'aura.js'), 'utf8')
const HTML = fs.readFileSync(path.join(ROOT, 'web', 'index.html'), 'utf8')

let failed = 0
function check(name, fn) {
  try {
    fn()
    console.log(`PASS ${name}`)
  } catch (error) {
    failed += 1
    console.log(`FAIL ${name}: ${error && error.message ? error.message : error}`)
  }
}

check('share button exists in the controls bar', () => {
  // Menu button, not a floating pill over the visualization.
  assert.match(HTML, /<div id="aura-controls">[\s\S]*id="aura-share-audio"[\s\S]*<\/div>/)
  assert.match(PAGE, /dom\.shareAudio = document\.getElementById\('aura-share-audio'\)/)
})

check('capture uses getDisplayMedia with audio, video discarded', () => {
  assert.match(PAGE, /navigator\.mediaDevices\.getDisplayMedia\(\{[^}]*audio:/s)
  assert.match(PAGE, /stream\.getVideoTracks\(\)\.forEach\(\(t\) => \{ try \{ t\.stop\(\);/)
})

check('samples feed feedPcm as local frames', () => {
  assert.match(PAGE, /feedPcm\(\{ samples, rate: audio\.ctx\.sampleRate, seq: browserCap\.seq, silence: false \}, true\)/)
})

check('server PCM is gated out while browser capture is active', () => {
  assert.match(PAGE, /if \(state\.browserCapture && !local\) return;/)
})

check('captured audio never reaches the speakers', () => {
  assert.match(PAGE, /mute\.gain\.value = 0/)
})

check('sharing clears the capture blocker and stopping restores it', () => {
  assert.match(PAGE, /unblock\('capture'\)/)
  assert.match(PAGE, /syncCaptureFallback\(state\.capture\)/)
})

check('iframe grants display-capture so getDisplayMedia works embedded', () => {
  const PLUGIN = fs.readFileSync(path.join(ROOT, 'desktop', 'plugin.js'), 'utf8')
  assert.match(PLUGIN, /allow: '[^']*display-capture/)
})

check('overlay mode keeps warning messages visible', () => {
  assert.match(HTML, /html\.aura-overlay #aura-message\[data-tone="warn"\]:not\(\[hidden\]\)/)
})

check('share click lazily inits audio when boot skipped it', () => {
  // A token 401 at boot used to gate initAudio, leaving audio.ctx null
  // forever; the click (a user gesture) must init it on demand.
  assert.match(PAGE, /Boot may have skipped initAudio/)
  assert.match(PAGE, /try \{ await initAudio\(\); \} catch/)
})

check('boot retries a 401 health check before blocking on token', () => {
  // The dashboard session often expires mid-re-auth; a single 401 used to
  // pin the token blocker forever.
  assert.match(PAGE, /for \(const delay of \[0, 400, 900, 1600\]\)/)
  assert.match(PAGE, /if \(health && health\.status !== 401\) break/)
})

check('ticket dials omit the token query', () => {
  // The WS gate rejects URL credentials when a plugin ticket is presented.
  assert.match(PAGE, /new WebSocket\(wsUrl\(false\), \['hermes-plugin-v1', 'hermes-plugin-ticket\.' \+ ticket\]\)/)
})

check('connect mints a plugin socket ticket for browser dials', () => {
  // Without the hermes-plugin-ticket subprotocol the Webapp WS gate
  // closes browser dials with 4401 and the visual never gets frames.
  assert.match(PAGE, /socket-ticket\?socket=plugin&plugin=aura/)
  assert.match(PAGE, /'hermes-plugin-ticket\.' \+ ticket/)
})

check('client sends no Authorization header through /view', () => {
  // The dashboard gate 401s any invalid Bearer before the proxy runs; the
  // proxy injects the Aura token server-side.
  assert.doesNotMatch(PAGE, /headers\.Authorization = 'Bearer ' \+ TOKEN/)
})

check('boot keeps re-probing /healthz after a persistent 401', () => {
  // The dashboard session recovers when the SPA refreshes it; boot must
  // self-heal instead of pinning the token blocker until a manual reload.
  assert.match(PAGE, /setInterval\(async \(\) => \{\s+const again = await getJson\('\/healthz'\)/)
  assert.match(PAGE, /unblock\('token'\);/)
  assert.match(PAGE, /await finishBoot\(again\);/)
})

check('boot inits audio even when the token blocker is set', () => {
  assert.match(PAGE, /Audio init needs no token; only the socket does/)
})

if (failed) process.exit(1)
