#!/usr/bin/env node
/**
 * Generates `src/api/generated.ts` from an OpenAPI 3 document.
 *
 * The FastAPI app publishes its spec at `/api/openapi.json`. Two ways to feed it:
 *
 *   # 1. from a running backend (default)
 *   npm run api:types
 *
 *   # 2. from a checked-in snapshot — works offline, used by CI
 *   npm run api:types -- --from-file openapi.json
 *
 * The script is deliberately a no-op *success* when neither source is available:
 * `npm run build` must not fail on a machine without the backend. It prints what
 * it did so a missing generation is never mistaken for a successful one.
 *
 * Design notes
 * ------------
 * - Output is generated code, prefixed with a banner; do not hand-edit it.
 * - The handwritten DTOs in `src/api/types.ts` remain the stable surface the views
 *   consume. Generated `paths`/`components` are additive: they let a reviewer diff
 *   the contract against what the UI assumes.
 * - Secrets never appear here — the spec is public and the admin token is a header
 *   supplied at runtime.
 */

import { readFile, writeFile, mkdir } from 'node:fs/promises'
import { existsSync } from 'node:fs'
import { join, resolve } from 'node:path'

const ROOT = resolve(import.meta.dirname, '..')
const OUT_FILE = join(ROOT, 'src', 'api', 'generated.ts')
const DEFAULT_URL = process.env.TRAIDER_OPENAPI_URL || 'http://127.0.0.1:8000/api/openapi.json'
const TIMEOUT_MS = 4000

/* ------------------------------------------------------------------------- */
/* CLI                                                                       */
/* ------------------------------------------------------------------------- */

function argValue(flag) {
  const index = process.argv.indexOf(flag)
  if (index === -1) return null
  const value = process.argv[index + 1]
  if (!value || value.startsWith('--')) return null
  return value
}

const fromFile = argValue('--from-file')
const fromUrl = argValue('--url')
const quiet = process.argv.includes('--quiet')

function log(message) {
  if (!quiet) console.log(message)
}

/* ------------------------------------------------------------------------- */
/* Spec loading                                                              */
/* ------------------------------------------------------------------------- */

async function loadFromFile(path) {
  const absolute = resolve(ROOT, path)
  if (!existsSync(absolute)) {
    log(`api:types: файл спецификации не найден — ${absolute}`)
    return null
  }
  const text = await readFile(absolute, 'utf8')
  return parseSpec(text, `file:${path}`)
}

async function loadFromUrl(url) {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), TIMEOUT_MS)
  try {
    const response = await fetch(url, {
      signal: controller.signal,
      headers: { Accept: 'application/json' },
    })
    if (!response.ok) {
      log(`api:types: backend ответил HTTP ${response.status} на ${url}`)
      return null
    }
    const text = await response.text()
    return parseSpec(text, `url:${url}`)
  } catch (error) {
    const reason = error?.name === 'AbortError' ? 'таймаут' : (error?.message ?? 'нет связи')
    log(`api:types: не удалось получить спецификацию (${reason})`)
    return null
  } finally {
    clearTimeout(timer)
  }
}

function parseSpec(text, source) {
  try {
    const spec = JSON.parse(text)
    if (!spec || typeof spec !== 'object' || !spec.paths) {
      log(`api:types: ${source} не похож на OpenAPI-документ (нет поля "paths")`)
      return null
    }
    return { spec, source }
  } catch (error) {
    log(`api:types: ${source} содержит некорректный JSON — ${error.message}`)
    return null
  }
}

/* ------------------------------------------------------------------------- */
/* Generation                                                                */
/* ------------------------------------------------------------------------- */

/** JSON Schema object → TypeScript type. Covers the subset FastAPI emits. */
function schemaToTs(schema, indent = 0) {
  if (!schema || typeof schema !== 'object') return 'unknown'

  if (schema.$ref) {
    const ref = String(schema.$ref)
    const name = ref.split('/').pop() ?? 'unknown'
    return sanitize(name)
  }

  if (schema.anyOf || schema.oneOf) {
    const variants = schema.anyOf ?? schema.oneOf
    const types = variants.map((variant) => schemaToTs(variant, indent))
    const unique = [...new Set(types)]
    return unique.length === 1 ? (unique[0] ?? 'unknown') : unique.join(' | ')
  }

  if (Array.isArray(schema.enum)) {
    if (schema.enum.length === 0) return 'never'
    return schema.enum.map((value) => (typeof value === 'string' ? `'${value}'` : String(value))).join(' | ')
  }

  if (Array.isArray(schema.allOf)) {
    const parts = schema.allOf.map((part) => schemaToTs(part, indent))
    return parts.length === 1 ? (parts[0] ?? 'unknown') : parts.map((p) => `(${p})`).join(' & ')
  }

  if (schema.type === 'array') {
    const item = schemaToTs(schema.items, indent)
    return needsParens(item) ? `(${item})[]` : `${item}[]`
  }

  if (schema.type === 'object' || schema.properties) {
    const properties = schema.properties ?? {}
    const required = new Set(Array.isArray(schema.required) ? schema.required : [])
    const keys = Object.keys(properties)
    if (keys.length === 0) {
      if (schema.additionalProperties && typeof schema.additionalProperties === 'object') {
        return `Record<string, ${schemaToTs(schema.additionalProperties, indent)}>`
      }
      return 'Record<string, unknown>'
    }
    const pad = '  '.repeat(indent + 1)
    const lines = keys.map((key) => {
      const value = properties[key]
      const optional = required.has(key) ? '' : '?'
      const doc = typeof value?.description === 'string' ? value.description.replace(/\s+/g, ' ').trim() : ''
      const comment = doc ? `${pad}/** ${doc.replace(/\*\//g, '*\\/')} */\n` : ''
      return `${comment}${pad}${propertyName(key)}${optional}: ${schemaToTs(value, indent + 1)}`
    })
    return `{\n${lines.join('\n')}\n${'  '.repeat(indent)}}`
  }

  switch (schema.type) {
    case 'string':
      if (schema.format === 'date-time') return 'string'
      return 'string'
    case 'integer':
    case 'number':
      return 'number'
    case 'boolean':
      return 'boolean'
    case 'null':
      return 'null'
    default:
      return 'unknown'
  }
}

function needsParens(type) {
  return type.includes('|') || type.includes('&')
}

function propertyName(key) {
  return /^[A-Za-z_$][A-Za-z0-9_$]*$/.test(key) ? key : JSON.stringify(key)
}

function sanitize(name) {
  const cleaned = String(name).replace(/[^A-Za-z0-9_$]/g, '_')
  return /^[0-9]/.test(cleaned) ? `_${cleaned}` : cleaned
}

/** Human title from a generated operationId / path. */
function operationName(method, path, operation) {
  if (operation?.operationId) return sanitize(operation.operationId)
  const cleanedPath = path
    .replace(/[{}]/g, '')
    .split('/')
    .filter(Boolean)
    .map((part, index) => (index === 0 ? part : part.charAt(0).toUpperCase() + part.slice(1)))
    .join('')
  return sanitize(`${method}_${cleanedPath}`)
}

function generateTypes(spec, source) {
  const lines = []
  lines.push('/**')
  lines.push(' * AUTO-GENERATED FILE — do not edit by hand.')
  lines.push(' *')
  lines.push(` * Source : ${source}`)
  lines.push(` * Title  : ${spec.info?.title ?? 'Traider Pro API'}`)
  lines.push(` * Version: ${spec.info?.version ?? 'неизвестна'}`)
  lines.push(` * Generated: ${new Date().toISOString()}`)
  lines.push(' *')
  lines.push(' * Regenerate with `npm run api:types` (running backend) or')
  lines.push(' * `npm run api:types -- --from-file openapi.json` (offline snapshot).')
  lines.push(' *')
  lines.push(' * Hand-written view-facing DTOs live in `src/api/types.ts`; this file is the')
  lines.push(' * reviewer-facing mirror of the published contract.')
  lines.push(' */')
  lines.push('')

  /* ---- paths --------------------------------------------------------- */
  const paths = spec.paths ?? {}
  const pathKeys = Object.keys(paths).sort()

  lines.push('/** Every path in the published contract. */')
  lines.push('export type ApiPath =')
  if (pathKeys.length === 0) {
    lines.push('  never')
  } else {
    for (const path of pathKeys) lines.push(`  | ${JSON.stringify(path)}`)
  }
  lines.push('')

  lines.push('/** HTTP methods available per path. */')
  lines.push('export interface ApiRouteMap {')
  for (const path of pathKeys) {
    const operations = paths[path] ?? {}
    const methods = Object.keys(operations)
      .filter((key) => ['get', 'post', 'put', 'patch', 'delete', 'head', 'options'].includes(key))
      .sort()
    if (methods.length === 0) continue
    lines.push(`  ${JSON.stringify(path)}: ${methods.map((m) => `'${m}'`).join(' | ')}`)
  }
  lines.push('}')
  lines.push('')

  /* ---- operations ---------------------------------------------------- */
  lines.push('/** Operation ids, useful for logging and test names. */')
  lines.push('export type ApiOperationId =')
  const operationIds = []
  for (const path of pathKeys) {
    for (const [method, operation] of Object.entries(paths[path] ?? {})) {
      if (!['get', 'post', 'put', 'patch', 'delete'].includes(method)) continue
      operationIds.push(operationName(method, path, operation))
    }
  }
  if (operationIds.length === 0) {
    lines.push('  never')
  } else {
    for (const id of [...new Set(operationIds)].sort()) lines.push(`  | ${JSON.stringify(id)}`)
  }
  lines.push('')

  /* ---- components ---------------------------------------------------- */
  const schemas = spec.components?.schemas ?? {}
  const schemaNames = Object.keys(schemas).sort()

  if (schemaNames.length > 0) {
    lines.push('/* ------------------------------------------------------------------ */')
    lines.push('/* Component schemas                                                   */')
    lines.push('/* ------------------------------------------------------------------ */')
    lines.push('')
    for (const name of schemaNames) {
      const schema = schemas[name] ?? {}
      if (typeof schema.description === 'string' && schema.description.trim()) {
        const doc = schema.description.replace(/\s+/g, ' ').trim().replace(/\*\//g, '*\\/')
        lines.push(`/** ${doc} */`)
      }
      lines.push(`export type ${sanitize(name)} = ${schemaToTs(schema)}`)
      lines.push('')
    }
  } else {
    lines.push('/* The published spec declares no reusable component schemas. */')
    lines.push('')
  }

  /* ---- security ------------------------------------------------------ */
  const securitySchemes = spec.components?.securitySchemes ?? {}
  const schemeNames = Object.keys(securitySchemes)
  if (schemeNames.length > 0) {
    lines.push('/* Authentication schemes declared by the API. */')
    lines.push('export type ApiSecurityScheme =')
    for (const name of schemeNames) lines.push(`  | ${JSON.stringify(name)}`)
    lines.push('')
  }

  return `${lines.join('\n')}\n`
}

/** Summary of the endpoints the UI actually calls, for a quick sanity check. */
function usedEndpointReport(spec) {
  const paths = Object.keys(spec.paths ?? {}).sort()
  return paths
}

/* ------------------------------------------------------------------------- */
/* Main                                                                      */
/* ------------------------------------------------------------------------- */

async function main() {
  let loaded = null

  if (fromFile) {
    loaded = await loadFromFile(fromFile)
  } else {
    loaded = await loadFromUrl(fromUrl ?? DEFAULT_URL)
    // Fall back to the checked-in snapshot so offline builds still work.
    if (!loaded && existsSync(join(ROOT, 'openapi.json'))) {
      log('api:types: backend недоступен, использую локальный openapi.json')
      loaded = await loadFromFile('openapi.json')
    }
  }

  if (!loaded) {
    log('api:types: спецификация недоступна — генерация пропущена.')
    log('api:types: типы берутся из src/api/types.ts (рукописное зеркало контракта).')
    log('api:types: чтобы сгенерировать, запустите backend или передайте --from-file openapi.json')
    // Deliberately exit 0: an offline build must not fail because the API is down.
    process.exit(0)
  }

  const { spec, source } = loaded
  const output = generateTypes(spec, source)

  await mkdir(join(ROOT, 'src', 'api'), { recursive: true })
  await writeFile(OUT_FILE, output, 'utf8')

  const pathCount = usedEndpointReport(spec).length
  const schemaCount = Object.keys(spec.components?.schemas ?? {}).length

  log('api:types: готово')
  log(`  источник : ${source}`)
  log(`  путей    : ${pathCount}`)
  log(`  схем     : ${schemaCount}`)
  log(`  файл     : src/api/generated.ts`)
}

main().catch((error) => {
  // Generation is a developer convenience; never break a build over it.
  console.warn(`api:types: непредвиденная ошибка — ${error?.message ?? error}`)
  process.exit(0)
})
