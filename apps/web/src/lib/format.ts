/**
 * Formatting helpers.
 *
 * Money is handled with `decimal.js` — never binary floating point. Values that
 * arrive as strings are parsed exactly; values that are genuinely absent render
 * as an em dash instead of a misleading `0`.
 */

import Decimal from 'decimal.js'

/* ------------------------------------------------------------------------- */
/* Constants                                                                 */
/* ------------------------------------------------------------------------- */

export const DASH = '—'
export const MOEX_TIMEZONE = 'Europe/Moscow'
export const MOEX_CURRENCY = 'RUB'

/* ------------------------------------------------------------------------- */
/* Decimal parsing                                                           */
/* ------------------------------------------------------------------------- */

export type DecimalLike = string | number | Decimal | null | undefined

/**
 * Parse a wire value into an exact Decimal. Returns `null` for anything that is
 * not a finite number, so callers can render an honest dash.
 */
export function toDecimal(value: DecimalLike): Decimal | null {
  if (value === null || value === undefined || value === '') return null
  if (value instanceof Decimal) return value.isFinite() ? value : null
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) return null
    return new Decimal(value)
  }
  const trimmed = String(value).trim()
  if (!trimmed || trimmed === DASH) return null
  try {
    const parsed = new Decimal(trimmed)
    return parsed.isFinite() ? parsed : null
  } catch {
    return null
  }
}

/* ------------------------------------------------------------------------- */
/* Number formatting                                                         */
/* ------------------------------------------------------------------------- */

const ruNumberCache = new Map<string, Intl.NumberFormat>()

function numberFormat(minimumFractionDigits: number, maximumFractionDigits: number): Intl.NumberFormat {
  const key = `${minimumFractionDigits}:${maximumFractionDigits}`
  let formatter = ruNumberCache.get(key)
  if (!formatter) {
    formatter = new Intl.NumberFormat('ru-RU', { minimumFractionDigits, maximumFractionDigits })
    ruNumberCache.set(key, formatter)
  }
  return formatter
}

/** `1234.5` → `1 234,50`. */
export function formatNumber(value: DecimalLike, decimals = 2): string {
  const decimal = toDecimal(value)
  if (!decimal) return DASH
  return numberFormat(decimals, decimals).format(decimal.toNumber())
}

/** Integer with grouping: `1234567` → `1 234 567`. */
export function formatInteger(value: DecimalLike): string {
  const decimal = toDecimal(value)
  if (!decimal) return DASH
  return numberFormat(0, 0).format(decimal.toDecimalPlaces(0, Decimal.ROUND_HALF_UP).toNumber())
}

const CURRENCY_SYMBOLS: Record<string, string> = { RUB: '₽', USD: '$', EUR: '€' }

/** Money with a currency suffix: `1 000 000,00 ₽`. */
export function formatMoney(value: DecimalLike, currency = MOEX_CURRENCY, decimals = 2): string {
  const decimal = toDecimal(value)
  if (!decimal) return DASH
  const symbol = CURRENCY_SYMBOLS[currency] ?? currency
  return `${numberFormat(decimals, decimals).format(decimal.toNumber())}\u00A0${symbol}`
}

/** Compact money for KPI cards: `1,24 млн ₽`. */
export function formatMoneyCompact(value: DecimalLike, currency = MOEX_CURRENCY): string {
  const decimal = toDecimal(value)
  if (!decimal) return DASH
  const symbol = CURRENCY_SYMBOLS[currency] ?? currency
  const absolute = decimal.abs()
  const sign = decimal.isNegative() ? '−' : ''
  if (absolute.gte(1_000_000_000)) {
    return `${sign}${numberFormat(0, 2).format(absolute.div(1_000_000_000).toNumber())}\u00A0млрд\u00A0${symbol}`
  }
  if (absolute.gte(1_000_000)) {
    return `${sign}${numberFormat(0, 2).format(absolute.div(1_000_000).toNumber())}\u00A0млн\u00A0${symbol}`
  }
  if (absolute.gte(10_000)) {
    return `${sign}${numberFormat(0, 1).format(absolute.div(1_000).toNumber())}\u00A0тыс.\u00A0${symbol}`
  }
  return formatMoney(decimal, currency, 0)
}

/** `0.0731` → `7,31 %`. `alreadyPercent` skips the ×100 for API values in %. */
export function formatPercent(
  value: DecimalLike,
  options?: { alreadyPercent?: boolean; decimals?: number },
): string {
  const decimal = toDecimal(value)
  if (!decimal) return DASH
  const decimals = options?.decimals ?? 2
  const scaled = options?.alreadyPercent ? decimal : decimal.times(100)
  return `${numberFormat(decimals, decimals).format(scaled.toNumber())}\u00A0%`
}

/** Ratio helper for `coverage_ratio` fields that may be 0..1 or 0..100. */
export function formatRatio(value: DecimalLike, decimals = 1): string {
  const decimal = toDecimal(value)
  if (!decimal) return DASH
  const normalized = decimal.gt(1) ? decimal.div(100) : decimal
  return formatPercent(normalized, { decimals })
}

/**
 * Turnover as a multiple of capital: `261.86` → `261,9 ×`.
 *
 * Turnover is *not* a percentage. `formatRatio` treats a value above 1 as a
 * fraction and divides by 100, so a real 524.9× turnover rendered as
 * «524,9 %» — a hundredfold understatement of how much the portfolio churned.
 */
export function formatMultiple(value: DecimalLike, decimals = 1): string {
  const decimal = toDecimal(value)
  if (!decimal) return DASH
  return `${numberFormat(decimals, decimals).format(decimal.toNumber())}\u00A0×`
}

/** Basis points: `12.5` → `12,5 б.п.` */
export function formatBps(value: DecimalLike, decimals = 1): string {
  const decimal = toDecimal(value)
  if (!decimal) return DASH
  return `${numberFormat(decimals, decimals).format(decimal.toNumber())}\u00A0б.п.`
}

/** Bytes → `1,4 ГБ`. */
export function formatBytes(value: DecimalLike): string {
  const decimal = toDecimal(value)
  if (!decimal || decimal.isNegative()) return DASH
  const units = ['Б', 'КБ', 'МБ', 'ГБ', 'ТБ']
  let size = decimal
  let unitIndex = 0
  while (size.gte(1024) && unitIndex < units.length - 1) {
    size = size.div(1024)
    unitIndex += 1
  }
  const decimals = unitIndex === 0 ? 0 : 1
  return `${numberFormat(0, decimals).format(size.toNumber())}\u00A0${units[unitIndex] ?? 'Б'}`
}

/** Seconds → `1 ч 12 мин`. Never negative. */
export function formatDuration(totalSeconds: DecimalLike): string {
  const decimal = toDecimal(totalSeconds)
  if (!decimal || decimal.isNegative()) return DASH
  const seconds = Math.floor(decimal.toNumber())
  if (seconds < 60) return `${seconds} с`
  const minutes = Math.floor(seconds / 60)
  if (minutes < 60) return `${minutes} мин`
  const hours = Math.floor(minutes / 60)
  const restMinutes = minutes % 60
  if (hours < 24) return restMinutes ? `${hours} ч ${restMinutes} мин` : `${hours} ч`
  const days = Math.floor(hours / 24)
  const restHours = hours % 24
  return restHours ? `${days} дн ${restHours} ч` : `${days} дн`
}

/* ------------------------------------------------------------------------- */
/* Delta / sign helpers                                                      */
/* ------------------------------------------------------------------------- */

export type SignTone = 'positive' | 'negative' | 'neutral'

export function signOf(value: DecimalLike): SignTone {
  const decimal = toDecimal(value)
  if (!decimal || decimal.isZero()) return 'neutral'
  return decimal.isNegative() ? 'negative' : 'positive'
}

/**
 * Signed money. The sign is spelled out (`+`/`−`) so colour is never the only
 * carrier of meaning (WCAG 1.4.1).
 */
export function formatSignedMoney(value: DecimalLike, currency = MOEX_CURRENCY, decimals = 2): string {
  const decimal = toDecimal(value)
  if (!decimal) return DASH
  const sign = decimal.isNegative() ? '−' : decimal.isZero() ? '' : '+'
  return `${sign}${formatMoney(decimal.abs(), currency, decimals)}`
}

export function formatSignedPercent(
  value: DecimalLike,
  options?: { alreadyPercent?: boolean; decimals?: number },
): string {
  const decimal = toDecimal(value)
  if (!decimal) return DASH
  const sign = decimal.isNegative() ? '−' : decimal.isZero() ? '' : '+'
  return `${sign}${formatPercent(decimal.abs(), options)}`
}

export function formatSignedNumber(value: DecimalLike, decimals = 2): string {
  const decimal = toDecimal(value)
  if (!decimal) return DASH
  const sign = decimal.isNegative() ? '−' : decimal.isZero() ? '' : '+'
  return `${sign}${formatNumber(decimal.abs(), decimals)}`
}

/* ------------------------------------------------------------------------- */
/* Dates / times — always displayed in Europe/Moscow                         */
/* ------------------------------------------------------------------------- */

const dateTimeFormatter = new Intl.DateTimeFormat('ru-RU', {
  timeZone: MOEX_TIMEZONE,
  day: '2-digit',
  month: '2-digit',
  year: 'numeric',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hour12: false,
})

const dateFormatter = new Intl.DateTimeFormat('ru-RU', {
  timeZone: MOEX_TIMEZONE,
  day: '2-digit',
  month: '2-digit',
  year: 'numeric',
})

const timeFormatter = new Intl.DateTimeFormat('ru-RU', {
  timeZone: MOEX_TIMEZONE,
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hour12: false,
})

const shortTimeFormatter = new Intl.DateTimeFormat('ru-RU', {
  timeZone: MOEX_TIMEZONE,
  hour: '2-digit',
  minute: '2-digit',
  hour12: false,
})

function parseDate(value: string | number | Date | null | undefined): Date | null {
  if (value === null || value === undefined || value === '') return null
  if (value instanceof Date) return Number.isNaN(value.getTime()) ? null : value
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? null : date
}

/** `2026-01-05T09:30:00Z` → `05.01.2026, 12:30:00` (МСК). */
export function formatDateTime(value: string | number | Date | null | undefined): string {
  const date = parseDate(value)
  if (!date) return DASH
  return dateTimeFormatter.format(date)
}

export function formatDate(value: string | number | Date | null | undefined): string {
  const date = parseDate(value)
  if (!date) return DASH
  return dateFormatter.format(date)
}

export function formatTime(value: string | number | Date | null | undefined): string {
  const date = parseDate(value)
  if (!date) return DASH
  return timeFormatter.format(date)
}

export function formatShortTime(value: string | number | Date | null | undefined): string {
  const date = parseDate(value)
  if (!date) return DASH
  return shortTimeFormatter.format(date)
}

/** Suffix used next to every timestamp so the timezone is never ambiguous. */
export function formatMsckZoneLabel(): string {
  return 'МСК'
}

/* ------------------------------------------------------------------------- */
/* Relative time — mirrors backend `timeutil.humanize_age`                   */
/* ------------------------------------------------------------------------- */

/** Returns Russian relative age: «только что», «5 с назад», «3 мин назад» … */
export function formatAge(value: string | number | Date | null | undefined, now = Date.now()): string {
  const date = parseDate(value)
  if (!date) return DASH
  const seconds = Math.max(0, Math.floor((now - date.getTime()) / 1000))
  if (seconds < 5) return 'только что'
  if (seconds < 60) return `${seconds} с назад`
  const minutes = Math.floor(seconds / 60)
  if (minutes < 60) return `${minutes} мин назад`
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return `${hours} ч назад`
  const days = Math.floor(hours / 24)
  return `${days} дн назад`
}

/** Coarse age bucket, used to decide whether a quote is stale. */
export type Freshness = 'fresh' | 'warm' | 'stale' | 'unknown'

export function freshnessOf(
  value: string | number | Date | null | undefined,
  thresholds: { warmSec?: number; staleSec?: number } = {},
  now = Date.now(),
): Freshness {
  const date = parseDate(value)
  if (!date) return 'unknown'
  const age = Math.max(0, (now - date.getTime()) / 1000)
  const warm = thresholds.warmSec ?? 60
  const stale = thresholds.staleSec ?? 600
  if (age <= warm) return 'fresh'
  if (age <= stale) return 'warm'
  return 'stale'
}

/* ------------------------------------------------------------------------- */
/* Durations between two timestamps                                          */
/* ------------------------------------------------------------------------- */

export function durationBetween(
  start: string | number | Date | null | undefined,
  end: string | number | Date | null | undefined,
): Decimal | null {
  const from = parseDate(start)
  if (!from) return null
  const to = parseDate(end) ?? new Date()
  return new Decimal(to.getTime() - from.getTime()).div(1000)
}

/* ------------------------------------------------------------------------- */
/* Series helpers                                                            */
/* ------------------------------------------------------------------------- */

/** Downsample a series for a chart without inventing intermediate points. */
export function thinSeries<T>(items: T[], maxPoints: number): T[] {
  if (items.length <= maxPoints || maxPoints <= 2) return items.slice()
  const step = (items.length - 1) / (maxPoints - 1)
  const result: T[] = []
  for (let index = 0; index < maxPoints; index += 1) {
    const sourceIndex = Math.round(index * step)
    const item = items[sourceIndex]
    if (item !== undefined) result.push(item)
  }
  return result
}

/** Max drawdown of an equity series, as a positive Decimal ratio (0..1). */
export function maxDrawdownOf(values: DecimalLike[]): Decimal | null {
  let peak: Decimal | null = null
  let worst = new Decimal(0)
  for (const raw of values) {
    const value = toDecimal(raw)
    if (!value) continue
    if (!peak || value.gt(peak)) peak = value
    if (peak && peak.gt(0)) {
      const drawdown = peak.minus(value).div(peak)
      if (drawdown.gt(worst)) worst = drawdown
    }
  }
  return peak ? worst : null
}
