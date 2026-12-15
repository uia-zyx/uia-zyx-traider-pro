#!/usr/bin/env node
/**
 * Removes compiler artifacts that `vue-tsc --build` can drop next to sources.
 *
 * Root cause: a composite project with `noEmit: false` emits `.js` + `.d.ts`
 * beside every `.ts`/`.vue` file. Those outputs are then picked up as *inputs* on
 * the next run, which fails with `TS5055: … would overwrite input file` and can
 * even mask real errors (a stale `foo.js` shadows `foo.ts`).
 *
 * The fix lives in `tsconfig.app.json` / `tsconfig.node.json` (`noEmit: true`).
 * This script is the safety net for a repo that was already polluted, and for
 * anyone who runs `tsc` by hand.
 *
 * Usage:
 *   node scripts/clean-artifacts.mjs          # delete, print a summary
 *   node scripts/clean-artifacts.mjs --check  # exit 1 if anything was found
 */

import { readdir, rm, stat } from 'node:fs/promises'
import { join, relative, resolve } from 'node:path'

const ROOT = resolve(import.meta.dirname, '..')
const SRC = join(ROOT, 'src')

/** Files under `src/` that are legitimate hand-written declarations. */
const KEEP = new Set(['src/env.d.ts'])

/** Directories that are never source (skipped defensively). */
const SKIP_DIRS = new Set(['node_modules', 'dist', '.git', 'coverage', '.vite'])

const checkOnly = process.argv.includes('--check')
const found = []

async function walk(directory) {
  let entries
  try {
    entries = await readdir(directory, { withFileTypes: true })
  } catch {
    return
  }

  for (const entry of entries) {
    const full = join(directory, entry.name)
    if (entry.isDirectory()) {
      if (SKIP_DIRS.has(entry.name)) continue
      await walk(full)
      continue
    }
    if (!entry.isFile()) continue

    const rel = relative(ROOT, full).split('\\').join('/')
    if (KEEP.has(rel)) continue

    const isDeclaration = entry.name.endsWith('.d.ts')
    const isJs = entry.name.endsWith('.js') || entry.name.endsWith('.jsx')
    const isMap = entry.name.endsWith('.js.map') || entry.name.endsWith('.d.ts.map')

    if (isDeclaration || isJs || isMap) {
      found.push({ rel, full })
    }
  }
}

const srcExists = await stat(SRC).then(
  () => true,
  () => false,
)

if (!srcExists) {
  console.error('clean-artifacts: src/ not found, nothing to do')
  process.exit(0)
}

await walk(SRC)

if (found.length === 0) {
  console.log('clean-artifacts: OK — no stray JavaScript or declaration files in src/')
  process.exit(0)
}

if (checkOnly) {
  console.error(
    `clean-artifacts: found ${found.length} stray artifact(s) in src/.\n` +
      'These are compiler output, not source. Run `npm run clean:artifacts` to remove them.\n',
  )
  for (const file of found) console.error(`  ${file.rel}`)
  process.exit(1)
}

let removed = 0
for (const file of found) {
  try {
    await rm(file.full, { force: true })
    removed += 1
  } catch (error) {
    console.error(`clean-artifacts: could not remove ${file.rel}: ${error.message}`)
  }
}

console.log(`clean-artifacts: removed ${removed} stray artifact(s) from src/`)
for (const file of found) console.log(`  - ${file.rel}`)
