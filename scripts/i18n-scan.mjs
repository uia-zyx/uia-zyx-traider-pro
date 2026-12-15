// Scan Vue SFC templates for visible English words (text nodes only).
// Usage: node scripts/i18n-scan.mjs
import { readdirSync, readFileSync, statSync } from 'node:fs'
import { join } from 'node:path'

const ROOT = 'apps/web/src'
const files = []
function walk(dir) {
  for (const name of readdirSync(dir)) {
    const full = join(dir, name)
    if (statSync(full).isDirectory()) walk(full)
    else if (full.endsWith('.vue')) files.push(full)
  }
}
walk(ROOT)

// Extract only text nodes from a template: a small state machine that respects
// quoted attribute values containing `>`.
function textNodes(template) {
  const out = []
  let i = 0
  while (i < template.length) {
    if (template.startsWith('<!--', i)) {
      const end = template.indexOf('-->', i + 4)
      i = end === -1 ? template.length : end + 3
      continue
    }
    if (template[i] === '<') {
      // Tag: scan to matching '>' outside quotes.
      let quote = null
      i += 1
      while (i < template.length) {
        const ch = template[i]
        if (quote) {
          if (ch === quote) quote = null
        } else if (ch === '"' || ch === "'") {
          quote = ch
        } else if (ch === '>') {
          i += 1
          break
        }
        i += 1
      }
      continue
    }
    // Text run until next '<' or '{{'.
    const start = i
    while (i < template.length && template[i] !== '<' && !template.startsWith('{{', i)) i += 1
    const text = template.slice(start, i)
    if (text.trim()) out.push(text)
    if (template.startsWith('{{', i)) {
      // Skip interpolation; keep it out of the Latin check (code identifiers live there).
      const end = template.indexOf('}}', i + 2)
      i = end === -1 ? template.length : end + 2
    }
  }
  return out
}

// Latin tokens that are legitimate in a Russian trading UI.
const ALLOW = new Set([
  'MOEX', 'ISS', 'API', 'PnL', 'P&L', 'Ridge', 'LightGBM', 'CatBoost', 'PPO', 'SAC', 'TD3',
  'Momentum', 'MeanReversion', 'SBER', 'GAZP', 'LKOH', 'RUB', 'USD', 'EUR', 'CNY', 'VWAP',
  'ATR', 'RSI', 'MACD', 'EMA', 'SMA', 'IC', 'bps', 'HTTP', 'SSE', 'JSON', 'CSV', 'Parquet',
  'DuckDB', 'SQLite', 'URL', 'ID', 'UUID', 'RAM', 'CPU', 'SPA', 'OK', 'TP', 'Pro', 'Traider',
  'paper', 'replay', 'live', 'test', 'val', 'cv', 'CV', 'Walk-forward', 'walk-forward',
  'Seed', 'Warmup', 'warmup', 'Embargo', 'Purge', 'Purge', 'Net', 'Spearman', 'Replay',
  'Enter', 'Esc', 'Genesis', 'Live', 'backend', 'localStorage', 'Backend', 'Iss', 'iss',
])
const LATIN_WORD = /[A-Za-z][A-Za-z'’&.-]{1,}/g

const perFile = new Map()
for (const file of files) {
  const src = readFileSync(file, 'utf8')
  const tStart = src.indexOf('<template>')
  const tEnd = src.lastIndexOf('</template>')
  if (tStart === -1 || tEnd === -1) continue
  const template = src.slice(tStart + 10, tEnd)
  const texts = textNodes(template)
  const words = texts.join('\n').match(LATIN_WORD) ?? []
  const suspicious = words.filter((w) => !ALLOW.has(w))
  if (suspicious.length) {
    const counts = new Map()
    for (const w of suspicious) counts.set(w, (counts.get(w) ?? 0) + 1)
    perFile.set(file, [...counts.entries()].sort((a, b) => b[1] - a[1]))
  }
}
const sorted = [...perFile.entries()].sort((a, b) => b[1].length - a[1].length)
for (const [file, words] of sorted) {
  console.log(`${file.replace(/\\/g, '/')}: ${words.map(([w, c]) => `${w}(${c})`).join(', ')}`)
}
const distinct = new Set(sorted.flatMap(([, w]) => w.map(([x]) => x)))
console.log(`\nTOTAL files=${sorted.length}, distinct=${distinct.size}`)
