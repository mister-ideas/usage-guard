// The chip's text/tooltip model, run against the real plugin.js with a stub SDK.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { chipModel } from '../../desktop/plugin.js'

const status = (state, providers, extra = {}) => ({ state, threshold_percent: 100, fail_open: false, providers, ...extra })
const p = (provider, state, ...used) => ({ provider, state, peak_percent: used.length ? Math.max(...used) : null,
  windows: used.map((u, i) => ({ label: ['Session', 'Weekly'][i], used_percent: u, resets: 'in 2h' })) })

test('ok shows the highest window across providers', () => {
  const m = chipModel(status('ok', [p('anthropic', 'ok', 42, 61), p('openai-codex', 'ok', 12)]))
  assert.equal(m.state, 'ok'); assert.equal(m.text, '61%')
  assert.match(m.tip, /anthropic: ok · Session 42% \(resets in 2h\) · Weekly 61%/)
})

test('blocked says blocked, not a percentage', () => {
  assert.equal(chipModel(status('blocked', [p('anthropic', 'blocked', 100)])).text, 'blocked')
})

test('no reading yet is spelled out, and fail_open is called out', () => {
  const m = chipModel(status('unverified', [p('anthropic', 'unverified')], { fail_open: true }))
  assert.equal(m.text, 'guard'); assert.match(m.tip, /fail_open is ON/); assert.match(m.tip, /allowed without a reading \(fail_open\) · no reading/)
})

test('an unreachable backend hides the chip instead of guessing', () => {
  assert.equal(chipModel(null).state, 'unknown')
  assert.equal(chipModel({}).state, 'unknown')
})

test('a provider never used is named as such and does not raise the peak', () => {
  const m = chipModel(status('ok', [p('anthropic', 'ok', 30), p('openai-codex', 'idle')]))
  assert.equal(m.text, '30%'); assert.match(m.tip, /openai-codex: not used yet$/m)
})

test('an old reading under the limit keeps the percentage and says it is old', () => {
  const m = chipModel(status('stale', [p('anthropic', 'stale', 33, 21)]))
  assert.equal(m.text, '33%'); assert.match(m.tip, /anthropic: reading is old, refreshed before the next request/)
})

test('a 100% that may really be 1% is named as such, and the gauge shows the confirmed peak', () => {
  const prov = { provider: 'anthropic', state: 'unverified', peak_percent: 27,
    windows: [{ label: 'Current session', used_percent: 100, resets: 'in 3h', ambiguous: true },
              { label: 'Current week', used_percent: 27, resets: 'in 3d' }] }
  const m = chipModel(status('unverified', [prov]))
  assert.equal(m.text, '27%')
  assert.match(m.tip, /Current session 100% \(may really be 1%; resets in 3h\)/)
  assert.doesNotMatch(m.tip, /fail_open/, 'an unconfirmed 100% is not a fail_open pass')
  assert.match(m.tip, /anthropic: allowed, the 100% is unconfirmed/)
})

test('providers that read the same account are listed once, naming each provider', () => {
  const sub = { ...p('claude-subscription-directsdk-experimental', 'blocked', 20, 27), source: 'anthropic' }
  const api = { ...p('anthropic', 'blocked', 20, 27), source: 'anthropic' }
  const m = chipModel(status('blocked', [sub, api, { ...p('openai-codex', 'idle'), source: 'openai-codex' }]))
  const lines = m.tip.split('\n')
  assert.equal(lines.filter(l => /Session 20%/.test(l)).length, 1, 'one entry per account')
  assert.match(m.tip, /anthropic and claude-subscription-directsdk-experimental: blocked · Session 20%/)
  assert.match(m.tip, /openai-codex: not used yet/)
})

test('the tooltip keeps one line per entry', () => {
  const src = readFileSync(new URL('../../desktop/plugin.js', import.meta.url), 'utf8')
  assert.match(src, /label: jsx\("span", \{ style: \{ whiteSpace: "pre-line" \}, children: model\.tip \}\)/)
})

test('the chip reads the redesign tokens, falling back to the classic ones', () => {
  const src = readFileSync(new URL('../../desktop/plugin.js', import.meta.url), 'utf8')
  assert.match(src, /const TYPE = "var\(--portal-type-micro-size, 0\.6875rem\)"/)
  assert.match(src, /"var\(--portal-text-primary, var\(--ui-text-tertiary\)\)"/)
  assert.match(src, /"var\(--portal-status-attention, var\(--ui-yellow\)\)"/)
  assert.match(src, /"var\(--portal-status-pending, var\(--ui-orange\)\)"/)
  assert.match(src, /"var\(--portal-status-error-ink, var\(--ui-red\)\)"/)
})
