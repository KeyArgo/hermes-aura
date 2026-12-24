/**
 * The desktop must accept both live-URL forms: the legacy absolute
 * http://127.0.0.1:<port>/ URL and the same-origin /view/ proxy URL that
 * /status now returns. Accepting only ^https?:// blanks the visualizer
 * for every user (not just reverse-proxy users) once /status switched.
 *
 * Run: node tests/test_view_url_gate.mjs
 */

import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const ROOT = path.resolve(HERE, '..')
const PLUGIN = fs.readFileSync(path.join(ROOT, 'desktop', 'plugin.js'), 'utf8')

const match = PLUGIN.match(/function isUsableLiveUrl\(url\) \{[\s\S]*?\n\}/)
assert.ok(match, 'isUsableLiveUrl helper must exist in desktop/plugin.js')
const helper = match[0]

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

check('accepts the legacy absolute loopback URL', () => {
  assert.ok(helper.includes('^https?'), 'helper must test for http(s) URLs')
  assert.ok(helper.includes('.test(url)'), 'helper must apply the URL test')
})

check('accepts the same-origin /view/ proxy URL', () => {
  assert.match(helper, /url\.startsWith\('\/api\/plugins\/aura\/view\/'\)/)
})

check('rejects empty and non-string URLs', () => {
  assert.match(helper, /typeof url !== 'string' \|\| !url/)
})

check('both live-URL gates use the helper', () => {
  assert.equal((PLUGIN.match(/isUsableLiveUrl\(/g) || []).length, 3,
    'helper definition plus liveUrl() and the poll gate')
})

check('AuraFilm renders same-origin /view/ sources', () => {
  // isCrossOriginToApp() throws on relative URLs, so the proxy form must be
  // explicitly allowed or the iframe never mounts and the page is blank.
  assert.match(PLUGIN, /function isProxySource\(url\)/)
  assert.match(PLUGIN, /!isCrossOriginToApp\(source\) && !isProxySource\(source\)/)
})

check('frameTargetOrigin names the app origin for proxy sources', () => {
  assert.match(PLUGIN, /if \(isProxySource\(src\)\) \{/)
})

check('visualizer frame accepts clicks, film frame stays click-through', () => {
  // pointer-events: none on the iframe swallows clicks meant for the
  // share-audio button inside the visualizer page.
  assert.match(PLUGIN, /pointerEvents: filmOpen\(\) \? 'none' : 'auto'/)
  assert.match(PLUGIN, /style\.pointerEvents = filmOpen\(\) \? 'none' : 'auto'/)
})

if (failed) process.exit(1)
